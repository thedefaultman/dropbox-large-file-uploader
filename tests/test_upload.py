"""Tests for upload.py against a local mock of the Dropbox API.

Run from the repository root:
    python -m unittest -v tests/test_upload.py

The mock speaks plain HTTP on 127.0.0.1. upload.py is run as a subprocess and
pointed at it with the test-only DROPBOX_* environment overrides.
"""

import base64
import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
UPLOAD_PY = os.path.join(os.path.dirname(HERE), "upload.py")

APP_KEY = "testappkey123"
APP_SECRET = "SECRET-app-secret-6f1c2b"
REFRESH_TOKEN = "REFRESH-token-9a8b7c6d5e"
BASIC_AUTH = base64.b64encode("{}:{}".format(APP_KEY, APP_SECRET).encode()).decode()
ROOT_NS = "3054040771"
HOME_NS = "10340040224"
MIB = 1024 * 1024
EMPTY_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"

START = "files/upload_session/start"
APPEND = "files/upload_session/append_v2"
FINISH = "files/upload_session/finish"
GET_METADATA = "files/get_metadata"
ACCOUNT = "users/get_current_account"
TOKEN = "oauth2/token"


def dropbox_hash(data):
    overall = hashlib.sha256()
    for i in range(0, len(data), 4 * MIB):
        overall.update(hashlib.sha256(data[i:i + 4 * MIB]).digest())
    return overall.hexdigest()


def load_upload_module():
    spec = importlib.util.spec_from_file_location("upload_under_test", UPLOAD_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------
# Mock Dropbox
# --------------------------------------------------------------------------

class MockDropbox(object):
    """In-memory Dropbox with two namespaces: the user's home and the team root.

    Without a Dropbox-API-Path-Root header, paths resolve in HOME_NS. With
    {".tag": "root", "root": ROOT_NS} they resolve in the team root, where
    /pipeline is a team folder. HOME_NS also has an unrelated private
    /pipeline folder, like the real account does.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.requests = []
        self.counters = {}
        self.faults = {}
        self.tokens = {}  # token -> "valid" | "expired"
        self.sessions = {}
        self.entries = {HOME_NS: {}, ROOT_NS: {}}
        self.blobs = {}
        self.add_folder(ROOT_NS, "/pipeline", shared_folder_id="11587899011")
        self.add_folder(HOME_NS, "/pipeline")
        self.add_folder(HOME_NS, "/zogate_pipeline", shared_folder_id="22222")

    # ---- setup helpers ---------------------------------------------------
    def add_folder(self, ns, path, shared_folder_id=None, read_only=False, no_access=False):
        meta = {
            ".tag": "folder",
            "name": path.rsplit("/", 1)[1],
            "path_lower": path.lower(),
            "path_display": path,
            "id": "id:" + uuid.uuid4().hex[:16],
        }
        if shared_folder_id:
            meta["shared_folder_id"] = shared_folder_id
            meta["sharing_info"] = {
                "read_only": read_only,
                "shared_folder_id": shared_folder_id,
                "traverse_only": False,
                "no_access": no_access,
            }
        elif read_only:
            meta["sharing_info"] = {"read_only": True, "parent_shared_folder_id": "1",
                                    "traverse_only": False, "no_access": False}
        self.entries[ns][path.lower()] = meta

    def add_file(self, ns, path, data):
        self._store_file(ns, path, data)

    def fault(self, endpoint, call_number, kind, **kwargs):
        rule = dict(kwargs)
        rule["kind"] = kind
        self.faults[(endpoint, call_number)] = rule

    # ---- queries for tests -----------------------------------------------
    def calls(self, endpoint=None):
        with self.lock:
            return [r for r in self.requests if endpoint is None or r["endpoint"] == endpoint]

    def endpoints(self):
        return [r["endpoint"] for r in self.calls()]

    # ---- request handling ------------------------------------------------
    def _json(self, status, obj, headers=None):
        return status, json.dumps(obj).encode("utf-8"), headers or {}

    def _error(self, status, summary, error):
        return self._json(status, {"error_summary": summary, "error": error})

    def handle(self, endpoint, headers, body):
        if endpoint == TOKEN:
            return self.h_token(headers, body)
        auth = headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return 400, b"Error in call to API function: missing Authorization header", {}
        state = self.tokens.get(auth[len("Bearer "):])
        if state is None:
            return self._error(401, "invalid_access_token/..", {".tag": "invalid_access_token"})
        if state == "expired":
            return self._error(401, "expired_access_token/..", {".tag": "expired_access_token"})
        ns = HOME_NS
        if "dropbox-api-path-root" in headers:
            try:
                root = json.loads(headers["dropbox-api-path-root"])
            except ValueError:
                return 400, b"bad Dropbox-API-Path-Root", {}
            if root.get(".tag") == "home":
                ns = HOME_NS
            else:
                ns = str(root.get("root") or root.get("namespace_id"))
            if ns not in self.entries:
                return self._error(422, "no_permission/..", {".tag": "no_permission"})
        handler = {
            ACCOUNT: self.h_account,
            GET_METADATA: self.h_get_metadata,
            START: self.h_start,
            APPEND: self.h_append,
            FINISH: self.h_finish,
        }.get(endpoint)
        if handler is None:
            return 404, b"unknown endpoint", {}
        return handler(ns, headers, body)

    def h_token(self, headers, body):
        if headers.get("authorization") != "Basic " + BASIC_AUTH:
            return self._json(400, {"error": "invalid_client", "error_description": "bad client credentials"})
        if headers.get("content-type") != "application/x-www-form-urlencoded":
            return 400, b"bad content type", {}
        form = urllib.parse.parse_qs(body.decode())
        if form.get("grant_type") != ["refresh_token"] or form.get("refresh_token") != [REFRESH_TOKEN]:
            return self._json(400, {"error": "invalid_grant", "error_description": "bad refresh token"})
        with self.lock:
            token = "sl.ACCESS-{}-{}".format(len(self.tokens) + 1, uuid.uuid4().hex)
            self.tokens[token] = "valid"
        return self._json(200, {"access_token": token, "token_type": "bearer", "expires_in": 14400})

    def h_account(self, ns, headers, body):
        if body not in (b"", b"null"):
            return 400, b"Error in call to API function \"users/get_current_account\": bad body", {}
        return self._json(200, {
            "account_id": "dbid:TESTACCOUNT",
            "email": "someone@example.com",
            "root_info": {".tag": "team", "root_namespace_id": ROOT_NS,
                          "home_namespace_id": HOME_NS, "home_path": "/Test User"},
        })

    def h_get_metadata(self, ns, headers, body):
        if headers.get("content-type") != "application/json":
            return 400, b"bad content type", {}
        arg = json.loads(body.decode("utf-8"))
        with self.lock:
            meta = self.entries[ns].get(arg["path"].lower())
        if meta is None:
            return self._error(409, "path/not_found/..", {".tag": "path", "path": {".tag": "not_found"}})
        return self._json(200, meta)

    def _content_arg(self, headers):
        if headers.get("content-type") != "application/octet-stream":
            return None, (400, b"bad content type", {})
        raw = headers.get("dropbox-api-arg", "")
        if any(ord(ch) > 126 for ch in raw):
            return None, (400, b"Dropbox-API-Arg must be ASCII", {})
        return json.loads(raw), None

    def h_start(self, ns, headers, body):
        arg, err = self._content_arg(headers)
        if err:
            return err
        with self.lock:
            session_id = "sess-" + uuid.uuid4().hex
            self.sessions[session_id] = bytearray(body)
        return self._json(200, {"session_id": session_id})

    def h_append(self, ns, headers, body):
        arg, err = self._content_arg(headers)
        if err:
            return err
        cursor = arg["cursor"]
        with self.lock:
            data = self.sessions.get(cursor["session_id"])
            if data is None:
                return self._error(409, "not_found/..", {".tag": "not_found"})
            if cursor["offset"] != len(data):
                return self._error(409, "incorrect_offset/..",
                                   {".tag": "incorrect_offset", "correct_offset": len(data)})
            data.extend(body)
        return 200, b"null", {}

    def h_finish(self, ns, headers, body):
        arg, err = self._content_arg(headers)
        if err:
            return err
        cursor = arg["cursor"]
        commit = arg["commit"]
        with self.lock:
            data = self.sessions.get(cursor["session_id"])
            if data is None:
                return self._error(409, "lookup_failed/not_found/..",
                                   {".tag": "lookup_failed", "lookup_failed": {".tag": "not_found"}})
            if cursor["offset"] != len(data):
                return self._error(409, "lookup_failed/incorrect_offset/..",
                                   {".tag": "lookup_failed",
                                    "lookup_failed": {".tag": "incorrect_offset", "correct_offset": len(data)}})
            content = bytes(data) + body
            path = commit["path"]
            mode = commit.get("mode", "add")
            if isinstance(mode, dict):
                mode = mode.get(".tag")
            # write permission along the way
            parts = path.split("/")
            for i in range(2, len(parts)):
                prefix = "/".join(parts[:i]).lower()
                entry = self.entries[ns].get(prefix)
                if entry and (entry.get("sharing_info") or {}).get("read_only"):
                    return self._error(409, "path/no_write_permission/..",
                                       {".tag": "path", "path": {".tag": "no_write_permission"}})
            existing = self.entries[ns].get(path.lower())
            if existing is not None:
                if existing[".tag"] == "folder":
                    return self._error(409, "path/conflict/folder/..",
                                       {".tag": "path", "path": {".tag": "conflict", "conflict": {".tag": "folder"}}})
                if mode == "add":
                    if existing["content_hash"] == dropbox_hash(content):
                        del self.sessions[cursor["session_id"]]
                        meta = dict(existing)
                        del meta[".tag"]
                        return self._json(200, meta)
                    if not commit.get("autorename"):
                        return self._error(409, "path/conflict/file/..",
                                           {".tag": "path", "path": {".tag": "conflict", "conflict": {".tag": "file"}}})
                    path = self._autorename(ns, path)
            meta = self._store_file(ns, path, content)
            del self.sessions[cursor["session_id"]]
        meta = dict(meta)
        del meta[".tag"]  # finish answers FileMetadata without a .tag
        return self._json(200, meta)

    def _autorename(self, ns, path):
        folder, _, name = path.rpartition("/")
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        k = 1
        while True:
            candidate = "{}/{} ({}){}".format(folder, stem, k, "." + ext if dot else "")
            if candidate.lower() not in self.entries[ns]:
                return candidate
            k += 1

    def _store_file(self, ns, path, data):
        parts = path.split("/")
        for i in range(2, len(parts)):
            prefix = "/".join(parts[:i])
            if prefix.lower() not in self.entries[ns]:
                self.add_folder(ns, prefix)
        meta = {
            ".tag": "file",
            "name": parts[-1],
            "path_lower": path.lower(),
            "path_display": path,
            "id": "id:" + uuid.uuid4().hex[:16],
            "size": len(data),
            "content_hash": dropbox_hash(data),
            "rev": uuid.uuid4().hex[:9],
        }
        self.entries[ns][path.lower()] = meta
        self.blobs[(ns, path.lower())] = bytes(data)
        return meta


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "MockDropbox/1.0"

    def log_message(self, *args):
        pass

    def do_POST(self):
        mock = self.server.mock
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path = self.path.split("?", 1)[0]
        endpoint = path[len("/2/"):] if path.startswith("/2/") else path.lstrip("/")
        headers = {k.lower(): v for k, v in self.headers.items()}
        with mock.lock:
            number = mock.counters[endpoint] = mock.counters.get(endpoint, 0) + 1
            arg = None
            if "dropbox-api-arg" in headers:
                try:
                    arg = json.loads(headers["dropbox-api-arg"])
                except ValueError:
                    arg = "unparseable"
            mock.requests.append({
                "endpoint": endpoint, "n": number, "headers": headers, "body_len": len(body),
                "body": body if length <= 4096 else None, "arg": arg, "time": time.monotonic(),
            })
            fault = mock.faults.get((endpoint, number))

        kind = fault["kind"] if fault else None
        if kind == "status":
            payload = fault.get("body", b"")
            if callable(payload):
                payload = payload(headers)
            if isinstance(payload, (dict, list)):
                payload = json.dumps(payload).encode()
            return self._send(fault["status"], payload, fault.get("headers") or {})
        if kind == "drop":
            self.close_connection = True
            return
        if kind == "expire_tokens":
            with mock.lock:
                for token in mock.tokens:
                    mock.tokens[token] = "expired"

        status, payload, extra = mock.handle(endpoint, headers, body)
        if kind == "bad_hash" and status == 200:
            obj = json.loads(payload)
            obj["content_hash"] = "0" * 64
            payload = json.dumps(obj).encode()
        if kind == "drop_after_apply":
            self.close_connection = True
            return
        if kind == "sleep_after_apply":
            time.sleep(fault["seconds"])
        self._send(status, payload, extra)

    def _send(self, status, payload, headers):
        try:
            self.send_response(status)
            content_type = "application/json"
            if payload and not payload.lstrip().startswith((b"{", b"[", b"null")):
                content_type = "text/plain; charset=utf-8"
            self.send_header("Content-Type", content_type)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class Result(object):
    def __init__(self, returncode, output, outputs):
        self.returncode = returncode
        self.output = output
        self.outputs = outputs


def parse_github_output(text):
    outputs = {}
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line:
            i += 1
            continue
        if "<<" in line and ("=" not in line or line.index("<<") < line.index("=")):
            name, delimiter = line.split("<<", 1)
            value_lines = []
            i += 1
            while lines[i] != delimiter:
                value_lines.append(lines[i])
                i += 1
            outputs[name] = "\n".join(value_lines)
        else:
            name, value = line.split("=", 1)
            outputs[name] = value
        i += 1
    return outputs


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

class UploadTestCase(unittest.TestCase):
    def setUp(self):
        self.mock = MockDropbox()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.mock = self.mock
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:{}".format(self.server.server_address[1])
        self.tmp = tempfile.mkdtemp(prefix="dbx-upload-test-")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_file(self, size, name="build.zip"):
        data = os.urandom(size)
        path = os.path.join(self.tmp, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path, data

    def run_upload(self, file_path, dropbox_path, chunk_bytes=None, inputs=None, env=None, timeout=90):
        child_env = {k: v for k, v in os.environ.items()
                     if not k.startswith(("INPUT_", "DROPBOX_", "GITHUB_", "PYTHONIOENCODING", "PYTHONUTF8"))}
        output_file = os.path.join(self.tmp, "github_output_" + uuid.uuid4().hex)
        open(output_file, "w").close()
        child_env.update({
            "INPUT_APP_KEY": APP_KEY,
            "INPUT_APP_SECRET": APP_SECRET,
            "INPUT_REFRESH_TOKEN": REFRESH_TOKEN,
            "INPUT_FILE_PATH": file_path,
            "INPUT_DROPBOX_PATH": dropbox_path,
            "DROPBOX_API_BASE": self.base,
            "DROPBOX_CONTENT_BASE": self.base,
            "DROPBOX_OAUTH_URL": self.base + "/oauth2/token",
            "DROPBOX_RETRY_BASE_SECONDS": "0.01",
            "GITHUB_OUTPUT": output_file,
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        })
        if chunk_bytes is not None:
            child_env["DROPBOX_CHUNK_BYTES"] = str(chunk_bytes)
        for name, value in (inputs or {}).items():
            child_env["INPUT_" + name.upper()] = value
        child_env.update(env or {})
        proc = subprocess.run([sys.executable, UPLOAD_PY], env=child_env, cwd=self.tmp,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        output = proc.stdout.decode("utf-8")  # strict: the script must print valid UTF-8
        with open(output_file, encoding="utf-8", newline="") as handle:
            raw_outputs = handle.read()
        self.assertNotIn("\r", raw_outputs)
        result = Result(proc.returncode, output, parse_github_output(raw_outputs))
        self.check_common_invariants(result)
        return result

    def check_common_invariants(self, result):
        # No secret may appear in the log, except on the ::add-mask:: line that hides the token.
        visible = "\n".join(line for line in result.output.splitlines() if not line.startswith("::add-mask::"))
        secrets = [APP_SECRET, REFRESH_TOKEN, BASIC_AUTH] + list(self.mock.tokens)
        for secret in secrets:
            self.assertNotIn(secret, visible, "secret leaked into the log:\n" + result.output)
        for token in self.mock.tokens:
            self.assertIn("::add-mask::" + token, result.output)
        for request in self.mock.calls():
            if request["endpoint"] in (START, APPEND, FINISH):
                self.assertEqual(request["headers"].get("content-type"), "application/octet-stream")
                raw_arg = request["headers"].get("dropbox-api-arg", "")
                self.assertTrue(raw_arg and all(ord(ch) < 127 for ch in raw_arg), raw_arg)

    def assert_ok(self, result):
        self.assertEqual(result.returncode, 0, result.output)
        self.assertIn("Success: uploaded", result.output)

    def assert_failed(self, result, *fragments):
        self.assertEqual(result.returncode, 1, result.output)
        self.assertIn("::error::", result.output)
        for fragment in fragments:
            self.assertIn(fragment, result.output)

    def stored(self, ns, path):
        return self.mock.blobs.get((ns, path.lower()))


class HomeModeTests(UploadTestCase):
    def test_small_file(self):
        path, data = self.make_file(1000)
        result = self.run_upload(path, "/zogate_pipeline/Proj/Repo/prod/build.zip")
        self.assert_ok(result)
        self.assertEqual(self.mock.endpoints(), [TOKEN, START, FINISH])
        start, finish = self.mock.calls(START)[0], self.mock.calls(FINISH)[0]
        self.assertEqual(start["body_len"], 0)
        self.assertEqual(start["arg"], {"close": False})
        self.assertEqual(finish["body_len"], 1000)
        self.assertEqual(finish["arg"]["cursor"]["offset"], 0)
        self.assertEqual(finish["arg"]["commit"], {
            "path": "/zogate_pipeline/Proj/Repo/prod/build.zip", "mode": "add",
            "autorename": True, "mute": False, "strict_conflict": False})
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/Proj/Repo/prod/build.zip"), data)
        self.assertIn("uploaded 0.0 / 0.0 MiB", result.output)

    def test_home_mode_sends_no_path_root_and_no_preflight(self):
        path, data = self.make_file(3 * MIB + 5)
        result = self.run_upload(path, "/zogate_pipeline/a/b.zip", chunk_bytes=MIB)
        self.assert_ok(result)
        for request in self.mock.calls():
            self.assertNotIn("dropbox-api-path-root", request["headers"])
        self.assertEqual(self.mock.calls(GET_METADATA), [])
        self.assertEqual(self.mock.calls(ACCOUNT), [])

    def test_home_mode_pipeline_goes_to_private_folder(self):
        # The gotcha: without the team root header, /pipeline is the private
        # /<name>/pipeline folder, not the team folder.
        path, data = self.make_file(2048)
        result = self.run_upload(path, "/pipeline/Proj/x.zip")
        self.assert_ok(result)
        self.assertEqual(self.stored(HOME_NS, "/pipeline/Proj/x.zip"), data)
        self.assertIsNone(self.stored(ROOT_NS, "/pipeline/Proj/x.zip"))

    def test_multi_chunk_file(self):
        chunk = 2 * MIB
        size = 9 * MIB + 123  # three 4 MiB hash blocks
        path, data = self.make_file(size)
        result = self.run_upload(path, "/zogate_pipeline/big.zip", chunk_bytes=chunk)
        self.assert_ok(result)
        self.assertEqual(self.mock.endpoints(), [TOKEN, START, APPEND, APPEND, APPEND, FINISH])
        self.assertEqual(self.mock.calls(START)[0]["body_len"], chunk)
        self.assertEqual([c["arg"]["cursor"]["offset"] for c in self.mock.calls(APPEND)],
                         [2 * MIB, 4 * MIB, 6 * MIB])
        self.assertEqual([c["body_len"] for c in self.mock.calls(APPEND)], [chunk] * 3)
        self.assertEqual(self.mock.calls(FINISH)[0]["arg"]["cursor"]["offset"], 8 * MIB)
        self.assertEqual(self.mock.calls(FINISH)[0]["body_len"], MIB + 123)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/big.zip"), data)
        self.assertEqual(result.outputs["content_hash"], dropbox_hash(data))
        self.assertEqual(result.outputs["size"], str(size))
        for line in ("uploaded 2.0 / 9.0 MiB", "uploaded 8.0 / 9.0 MiB", "uploaded 9.0 / 9.0 MiB"):
            self.assertIn(line, result.output)

    def test_size_exact_multiple_of_chunk(self):
        chunk = MIB
        path, data = self.make_file(3 * chunk)
        result = self.run_upload(path, "/zogate_pipeline/exact.zip", chunk_bytes=chunk)
        self.assert_ok(result)
        self.assertEqual(self.mock.endpoints(), [TOKEN, START, APPEND, FINISH])
        self.assertEqual([c["body_len"] for c in self.mock.calls()[1:]], [chunk, chunk, chunk])
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/exact.zip"), data)

    def test_size_equal_to_one_chunk(self):
        chunk = MIB
        path, data = self.make_file(chunk)
        result = self.run_upload(path, "/zogate_pipeline/one.zip", chunk_bytes=chunk)
        self.assert_ok(result)
        self.assertEqual(self.mock.endpoints(), [TOKEN, START, FINISH])
        self.assertEqual([c["body_len"] for c in self.mock.calls()[1:]], [0, chunk])
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/one.zip"), data)

    def test_empty_file(self):
        path, data = self.make_file(0)
        result = self.run_upload(path, "/zogate_pipeline/empty.zip")
        self.assert_ok(result)
        self.assertEqual(self.mock.endpoints(), [TOKEN, START, FINISH])
        self.assertEqual([c["body_len"] for c in self.mock.calls()[1:]], [0, 0])
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/empty.zip"), b"")
        self.assertEqual(result.outputs["size"], "0")
        self.assertEqual(result.outputs["content_hash"], EMPTY_SHA256)


class TeamModeTests(UploadTestCase):
    def expected_root_header(self, root=ROOT_NS):
        return {".tag": "root", "root": root}

    def test_team_mode_sends_path_root_on_every_call(self):
        path, data = self.make_file(5 * MIB + 7)
        target = "/pipeline/Proj/Repo/prod/Repo_build_2026-12-07_1.2.3.zip"
        result = self.run_upload(path, target, chunk_bytes=2 * MIB, inputs={"namespace": "team"})
        self.assert_ok(result)
        self.assertEqual(self.mock.endpoints(), [TOKEN, ACCOUNT, GET_METADATA, START, APPEND, FINISH])
        account = self.mock.calls(ACCOUNT)[0]
        self.assertNotIn("dropbox-api-path-root", account["headers"])
        self.assertEqual(account["headers"].get("content-type"), "application/json")
        self.assertEqual(account["body"], b"null")
        for request in self.mock.calls()[2:]:
            self.assertEqual(json.loads(request["headers"]["dropbox-api-path-root"]),
                             self.expected_root_header(), request["endpoint"])
        self.assertEqual(json.loads(self.mock.calls(GET_METADATA)[0]["body"]), {"path": "/pipeline"})
        self.assertEqual(self.stored(ROOT_NS, target), data)
        self.assertIsNone(self.stored(HOME_NS, target))
        self.assertEqual(result.outputs["path_display"], target)
        self.assertIn(ROOT_NS, result.output)
        self.assertIn("11587899011", result.output)
        self.assertNotIn("someone@example.com", result.output)

    def test_root_namespace_override_skips_account_lookup(self):
        path, data = self.make_file(4096)
        result = self.run_upload(path, "/pipeline/p/x.zip",
                                 inputs={"namespace": "team", "root_namespace_id": ROOT_NS})
        self.assert_ok(result)
        self.assertEqual(self.mock.endpoints(), [TOKEN, GET_METADATA, START, FINISH])
        for request in self.mock.calls()[1:]:
            self.assertEqual(json.loads(request["headers"]["dropbox-api-path-root"]), self.expected_root_header())
        self.assertEqual(self.stored(ROOT_NS, "/pipeline/p/x.zip"), data)

    def test_bad_root_namespace_override_fails_without_retry(self):
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/pipeline/p/x.zip",
                                 inputs={"namespace": "team", "root_namespace_id": "999"})
        self.assert_failed(result, "HTTP 422", "root_namespace_id")
        self.assertEqual(len(self.mock.calls(GET_METADATA)), 1)
        self.assertEqual(self.mock.calls(START), [])

    def test_preflight_fails_when_top_folder_missing(self):
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/pipline/Proj/x.zip", inputs={"namespace": "team"})
        self.assert_failed(result, "'/pipline' does not exist in the team space")
        self.assertEqual(self.mock.calls(START), [])
        self.assertNotIn("/pipline", self.mock.entries[ROOT_NS])

    def test_preflight_fails_when_read_only(self):
        self.mock.add_folder(ROOT_NS, "/pipeline", shared_folder_id="11587899011", read_only=True)
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/pipeline/Proj/x.zip", inputs={"namespace": "team"})
        self.assert_failed(result, "read-only")
        self.assertEqual(self.mock.calls(START), [])

    def test_preflight_fails_when_top_level_is_a_file(self):
        self.mock.add_file(ROOT_NS, "/notes.txt", b"hello")
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/notes.txt/x.zip", inputs={"namespace": "team"})
        self.assert_failed(result, "is a file, not a folder")
        self.assertEqual(self.mock.calls(START), [])

    def test_team_mode_refuses_file_at_team_root(self):
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/x.zip", inputs={"namespace": "team"})
        self.assert_failed(result, "existing top-level team folder")
        self.assertEqual(self.mock.calls(START), [])

    def set_root_info(self, root_info):
        original = self.mock.h_account

        def h_account(ns, headers, body):
            status, payload, extra = original(ns, headers, body)
            account = json.loads(payload)
            account["root_info"] = root_info
            return status, json.dumps(account).encode("utf-8"), extra

        self.mock.h_account = h_account

    def test_team_mode_fails_when_root_equals_home(self):
        # An account that is not on the team space: the header would change
        # nothing and /pipeline would be the private folder in its own folder.
        self.set_root_info({".tag": "user", "root_namespace_id": HOME_NS, "home_namespace_id": HOME_NS})
        path, _ = self.make_file(100)
        result = self.run_upload(path, "/pipeline/P/y.zip", inputs={"namespace": "team"})
        self.assert_failed(result, "no team space root", "namespace: home")
        self.assertEqual(self.mock.calls(GET_METADATA), [])
        self.assertEqual(self.mock.calls(START), [])
        self.assertIsNone(self.stored(HOME_NS, "/pipeline/P/y.zip"))

    def test_team_mode_accepts_distinct_user_root(self):
        # The real account's shape: .tag user, a root different from home, and a home_path.
        self.set_root_info({".tag": "user", "root_namespace_id": ROOT_NS, "home_namespace_id": HOME_NS,
                            "home_path": "/Test User"})
        path, data = self.make_file(100)
        result = self.run_upload(path, "/pipeline/P/u.zip", inputs={"namespace": "team"})
        self.assert_ok(result)
        self.assertEqual(self.stored(ROOT_NS, "/pipeline/P/u.zip"), data)

    def test_preflight_fails_when_top_folder_is_not_shared(self):
        # root_namespace_id pointing at the account's own folder: /pipeline is
        # then the private folder there, which is not a shared team folder.
        path, _ = self.make_file(100)
        result = self.run_upload(path, "/pipeline/P/z.zip",
                                 inputs={"namespace": "team", "root_namespace_id": HOME_NS})
        self.assert_failed(result, "'/pipeline' is not a shared team folder")
        self.assertEqual(self.mock.calls(START), [])
        self.assertIsNone(self.stored(HOME_NS, "/pipeline/P/z.zip"))

    def test_non_ascii_path_round_trips(self):
        path, data = self.make_file(3 * MIB, name="büild.zip")
        target = "/pipeline/Prøject/ビルド ✓ é\u007f.zip"
        result = self.run_upload(path, target, chunk_bytes=MIB, inputs={"namespace": "team"})
        self.assert_ok(result)
        finish = self.mock.calls(FINISH)[0]
        raw = finish["headers"]["dropbox-api-arg"]
        self.assertTrue(all(ord(ch) < 127 for ch in raw), raw)
        self.assertIn("\\u30d3", raw)
        self.assertIn("\\u007f", raw)
        self.assertEqual(finish["arg"]["commit"]["path"], target)
        self.assertEqual(self.stored(ROOT_NS, target), data)
        self.assertEqual(result.outputs["path_display"], target)
        self.assertIn(target, result.output)


class RetryTests(UploadTestCase):
    def test_429_honors_retry_after_header(self):
        self.mock.fault(START, 1, "status", status=429, headers={"Retry-After": "1"},
                        body={"error_summary": "too_many_requests/..",
                              "error": {"reason": {".tag": "too_many_requests"}, "retry_after": 1}})
        path, data = self.make_file(1000)
        result = self.run_upload(path, "/zogate_pipeline/r.zip")
        self.assert_ok(result)
        starts = self.mock.calls(START)
        self.assertEqual(len(starts), 2)
        self.assertGreaterEqual(starts[1]["time"] - starts[0]["time"], 0.9)
        self.assertIn("Retry-After", result.output)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/r.zip"), data)

    def test_429_honors_retry_after_in_body(self):
        self.mock.fault(FINISH, 1, "status", status=429,
                        body={"error_summary": "too_many_write_operations/..",
                              "error": {"reason": {".tag": "too_many_write_operations"}, "retry_after": 1}})
        path, data = self.make_file(1000)
        result = self.run_upload(path, "/zogate_pipeline/r.zip")
        self.assert_ok(result)
        finishes = self.mock.calls(FINISH)
        self.assertEqual(len(finishes), 2)
        self.assertGreaterEqual(finishes[1]["time"] - finishes[0]["time"], 0.9)

    def test_transient_500_then_success(self):
        self.mock.fault(APPEND, 1, "status", status=500, body=b"Internal Server Error")
        self.mock.fault(FINISH, 1, "status", status=503, body=b"Service Unavailable")
        path, data = self.make_file(3 * MIB + 1)
        result = self.run_upload(path, "/zogate_pipeline/t.zip", chunk_bytes=MIB)
        self.assert_ok(result)
        appends = self.mock.calls(APPEND)
        self.assertEqual([c["arg"]["cursor"]["offset"] for c in appends], [MIB, MIB, 2 * MIB])
        self.assertEqual(len(self.mock.calls(FINISH)), 2)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/t.zip"), data)

    def test_network_error_before_apply_then_success(self):
        self.mock.fault(START, 1, "drop")
        self.mock.fault(TOKEN, 1, "drop")
        path, data = self.make_file(5000)
        result = self.run_upload(path, "/zogate_pipeline/n.zip")
        self.assert_ok(result)
        self.assertIn("network error", result.output)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/n.zip"), data)

    def test_gives_up_after_five_attempts(self):
        for n in range(1, 7):
            self.mock.fault(START, n, "status", status=500, body=b"down")
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/zogate_pipeline/x.zip")
        self.assert_failed(result, "failed after 5 attempts")
        self.assertEqual(len(self.mock.calls(START)), 5)

    def test_non_retryable_400_fails_immediately(self):
        self.mock.fault(START, 1, "status", status=400, body=b"Error in call to API function: bad arg")
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/zogate_pipeline/x.zip")
        self.assert_failed(result, "HTTP 400", "bad arg")
        self.assertEqual(len(self.mock.calls(START)), 1)

    def test_append_applied_but_connection_dropped_resumes_at_correct_offset(self):
        self.mock.fault(APPEND, 1, "drop_after_apply")
        path, data = self.make_file(4 * MIB + 10)
        result = self.run_upload(path, "/zogate_pipeline/d.zip", chunk_bytes=MIB)
        self.assert_ok(result)
        offsets = [c["arg"]["cursor"]["offset"] for c in self.mock.calls(APPEND)]
        # 1 MiB applied but unanswered, retry gets incorrect_offset(2 MiB), then 2 and 3 MiB
        self.assertEqual(offsets, [MIB, MIB, 2 * MIB, 3 * MIB])
        self.assertIn("Dropbox already has 2097152 bytes", result.output)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/d.zip"), data)

    def test_append_applied_but_timed_out_resumes_at_correct_offset(self):
        self.mock.fault(APPEND, 2, "sleep_after_apply", seconds=2.5)
        path, data = self.make_file(4 * MIB + 10)
        result = self.run_upload(path, "/zogate_pipeline/to.zip", chunk_bytes=MIB,
                                 env={"DROPBOX_HTTP_TIMEOUT_SECONDS": "1"})
        self.assert_ok(result)
        offsets = [c["arg"]["cursor"]["offset"] for c in self.mock.calls(APPEND)]
        self.assertEqual(offsets, [MIB, 2 * MIB, 2 * MIB, 3 * MIB])
        self.assertIn("network error", result.output)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/to.zip"), data)

    def test_finish_applied_but_dropped_is_recovered(self):
        self.mock.fault(FINISH, 1, "drop_after_apply")
        path, data = self.make_file(2 * MIB + 3)
        result = self.run_upload(path, "/zogate_pipeline/f.zip", chunk_bytes=MIB)
        self.assert_ok(result)
        self.assertEqual(len(self.mock.calls(FINISH)), 2)
        self.assertEqual(json.loads(self.mock.calls(GET_METADATA)[0]["body"]), {"path": "/zogate_pipeline/f.zip"})
        self.assertEqual(result.outputs["path_display"], "/zogate_pipeline/f.zip")
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/f.zip"), data)

    def test_finish_409_too_many_write_operations_is_retried(self):
        # Write contention in the shared team folder. Dropbox says to retry.
        self.mock.fault(FINISH, 1, "status", status=409, headers={"Retry-After": "1"},
                        body={"error_summary": "too_many_write_operations/..",
                              "error": {".tag": "too_many_write_operations"}})
        path, data = self.make_file(3 * MIB + 5)
        target = "/pipeline/P/R/prod/w.zip"
        result = self.run_upload(path, target, chunk_bytes=MIB, inputs={"namespace": "team"})
        self.assert_ok(result)
        finishes = self.mock.calls(FINISH)
        self.assertEqual([(c["arg"]["cursor"]["offset"], c["body_len"]) for c in finishes],
                         [(3 * MIB, 5), (3 * MIB, 5)])
        self.assertGreaterEqual(finishes[1]["time"] - finishes[0]["time"], 0.9)
        self.assertIn("HTTP 409 too_many_write_operations", result.output)
        self.assertEqual(self.stored(ROOT_NS, target), data)

    def test_finish_409_path_too_many_write_operations_after_append_ends_with_empty_finish(self):
        # WriteError form: the finish data was already appended to the session,
        # so the retry gets incorrect_offset and an empty finish completes it.
        original = self.mock.h_finish
        state = {"calls": 0}

        def h_finish(ns, headers, body):
            state["calls"] += 1
            if state["calls"] == 1:
                arg = json.loads(headers["dropbox-api-arg"])
                with self.mock.lock:
                    self.mock.sessions[arg["cursor"]["session_id"]].extend(body)
                return self.mock._error(409, "path/too_many_write_operations/..",
                                        {".tag": "path", "path": {".tag": "too_many_write_operations"}})
            return original(ns, headers, body)

        self.mock.h_finish = h_finish
        path, data = self.make_file(2 * MIB + 9)
        target = "/pipeline/P/R/prod/c.zip"
        result = self.run_upload(path, target, chunk_bytes=MIB, inputs={"namespace": "team"})
        self.assert_ok(result)
        self.assertEqual([(c["arg"]["cursor"]["offset"], c["body_len"]) for c in self.mock.calls(FINISH)],
                         [(2 * MIB, 9), (2 * MIB, 9), (2 * MIB + 9, 0)])
        self.assertEqual(self.stored(ROOT_NS, target), data)

    def test_finish_409_too_many_write_operations_gives_up_after_five_attempts(self):
        for n in range(1, 7):
            self.mock.fault(FINISH, n, "status", status=409,
                            body={"error_summary": "too_many_write_operations/..",
                                  "error": {".tag": "too_many_write_operations"}})
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/zogate_pipeline/x.zip")
        self.assert_failed(result, "failed after 5 attempts", "too_many_write_operations")
        self.assertEqual(len(self.mock.calls(FINISH)), 5)

    def test_committed_finish_then_incorrect_offset_then_closed_is_recovered(self):
        # finish commits the file but the answer is lost. Its retry gets
        # incorrect_offset, and the empty finish after that gets closed. The
        # file is in Dropbox, so the step must find it and succeed.
        original = self.mock.h_finish
        committed = {}

        def h_finish(ns, headers, body):
            arg = json.loads(headers["dropbox-api-arg"])
            session_id = arg["cursor"]["session_id"]
            if session_id in committed:
                if arg["cursor"]["offset"] != committed[session_id]:
                    return self.mock._error(409, "lookup_failed/incorrect_offset/..",
                                            {".tag": "lookup_failed",
                                             "lookup_failed": {".tag": "incorrect_offset",
                                                               "correct_offset": committed[session_id]}})
                return self.mock._error(409, "lookup_failed/closed/..",
                                        {".tag": "lookup_failed", "lookup_failed": {".tag": "closed"}})
            with self.mock.lock:
                length = len(self.mock.sessions[session_id]) + len(body)
            status, payload, extra = original(ns, headers, body)
            if status == 200:
                committed[session_id] = length
            return status, payload, extra

        self.mock.h_finish = h_finish
        self.mock.fault(FINISH, 1, "drop_after_apply")
        path, data = self.make_file(2 * MIB + 3)
        result = self.run_upload(path, "/zogate_pipeline/f.zip", chunk_bytes=MIB)
        self.assert_ok(result)
        self.assertEqual([(c["arg"]["cursor"]["offset"], c["body_len"]) for c in self.mock.calls(FINISH)],
                         [(2 * MIB, 3), (2 * MIB, 3), (2 * MIB + 3, 0)])
        self.assertEqual(json.loads(self.mock.calls(GET_METADATA)[0]["body"]), {"path": "/zogate_pipeline/f.zip"})
        self.assertEqual(result.outputs["path_display"], "/zogate_pipeline/f.zip")
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/f.zip"), data)

    def test_expired_token_mid_upload_refreshes_and_continues(self):
        self.mock.fault(APPEND, 2, "expire_tokens")
        path, data = self.make_file(4 * MIB)
        result = self.run_upload(path, "/zogate_pipeline/e.zip", chunk_bytes=MIB)
        self.assert_ok(result)
        self.assertEqual(len(self.mock.calls(TOKEN)), 2)
        tokens = list(self.mock.tokens)
        appends = self.mock.calls(APPEND)
        self.assertEqual(appends[1]["headers"]["authorization"], "Bearer " + tokens[0])
        self.assertEqual(appends[2]["headers"]["authorization"], "Bearer " + tokens[1])
        self.assertEqual(self.mock.calls(FINISH)[0]["headers"]["authorization"], "Bearer " + tokens[1])
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/e.zip"), data)


class FailureTests(UploadTestCase):
    def test_conflict_without_autorename_fails(self):
        self.mock.add_file(HOME_NS, "/zogate_pipeline/c.zip", b"other content")
        path, _ = self.make_file(100)
        result = self.run_upload(path, "/zogate_pipeline/c.zip", inputs={"autorename": "false"})
        self.assert_failed(result, "path/conflict/file", "will not replace or rename")
        self.assertEqual(len(self.mock.calls(FINISH)), 1)  # a conflict is not retried
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/c.zip"), b"other content")

    def test_autorename_warns_and_reports_final_path(self):
        self.mock.add_file(HOME_NS, "/zogate_pipeline/c.zip", b"other content")
        path, data = self.make_file(100)
        result = self.run_upload(path, "/zogate_pipeline/c.zip")
        self.assert_ok(result)
        self.assertEqual(result.outputs["path_display"], "/zogate_pipeline/c (1).zip")
        self.assertIn("::warning::Dropbox saved the file as '/zogate_pipeline/c (1).zip'", result.output)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/c (1).zip"), data)

    def test_overwrite_mode_replaces(self):
        self.mock.add_file(HOME_NS, "/zogate_pipeline/c.zip", b"other content")
        path, data = self.make_file(100)
        result = self.run_upload(path, "/zogate_pipeline/c.zip", inputs={"mode": "overwrite", "mute": "true"})
        self.assert_ok(result)
        self.assertEqual(self.mock.calls(FINISH)[0]["arg"]["commit"]["mode"], "overwrite")
        self.assertIs(self.mock.calls(FINISH)[0]["arg"]["commit"]["mute"], True)
        self.assertEqual(self.stored(HOME_NS, "/zogate_pipeline/c.zip"), data)
        self.assertNotIn("::warning::", result.output)

    def test_token_endpoint_invalid_grant(self):
        self.mock.fault(TOKEN, 1, "status", status=400,
                        body={"error": "invalid_grant",
                              "error_description": "refresh token {} is malformed".format(REFRESH_TOKEN)})
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/zogate_pipeline/x.zip")
        self.assert_failed(result, "invalid_grant", "DROPBOX_REFRESH_TOKEN")
        self.assertIn("refresh token *** is malformed", result.output)
        self.assertEqual(self.mock.endpoints(), [TOKEN])

    def test_token_endpoint_without_access_token(self):
        self.mock.fault(TOKEN, 1, "status", status=200, body={"token_type": "bearer"})
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/zogate_pipeline/x.zip")
        self.assert_failed(result, "without an access_token")
        self.assertEqual(self.mock.endpoints(), [TOKEN])

    def test_error_body_echoing_access_token_is_scrubbed(self):
        def echo(headers):
            return "rejected request with {}".format(headers["authorization"]).encode()
        self.mock.fault(START, 1, "status", status=403, body=echo)
        path, _ = self.make_file(10)
        result = self.run_upload(path, "/zogate_pipeline/x.zip")
        self.assert_failed(result, "HTTP 403", "Bearer ***")

    def test_content_hash_mismatch_fails(self):
        self.mock.fault(FINISH, 1, "bad_hash")
        path, _ = self.make_file(5000)
        result = self.run_upload(path, "/zogate_pipeline/h.zip")
        self.assert_failed(result, "content hash check failed")
        self.assertEqual(result.outputs, {})

    def test_validation_errors_make_no_network_calls(self):
        path, _ = self.make_file(10)
        cases = [
            ({"chunk_size_mb": "6"}, "multiple of 4"),
            ({"chunk_size_mb": "0"}, "multiple of 4"),
            ({"chunk_size_mb": "152"}, "multiple of 4"),
            ({"chunk_size_mb": "64MB"}, "whole number"),
            ({"namespace": "teams"}, "'home' or 'team'"),
            ({"namespace": ""}, "input 'namespace' is empty"),
            ({"namespace": "  "}, "input 'namespace' is empty"),
            ({"mode": "update"}, "'add' or 'overwrite'"),
            ({"autorename": "yes"}, "'true' or 'false'"),
            ({"mute": "1"}, "'true' or 'false'"),
            ({"root_namespace_id": "123"}, "only used with namespace: team"),
            ({"namespace": "team", "root_namespace_id": "abc"}, "must be a number"),
            ({"dropbox_path": "pipeline/x.zip"}, "must start with '/'"),
            ({"dropbox_path": "/pipeline/folder/"}, "must not end with '/'"),
            ({"dropbox_path": "/pipeline//x.zip"}, "empty folder name"),
            ({"file_path": os.path.join(self.tmp, "missing.zip")}, "does not exist"),
            ({"refresh_token": ""}, "missing required input(s): refresh_token"),
        ]
        for inputs, message in cases:
            with self.subTest(inputs=inputs):
                result = self.run_upload(path, "/zogate_pipeline/x.zip", inputs=inputs)
                self.assert_failed(result, message)
        self.assertEqual(self.mock.calls(), [])

    def test_github_output_written(self):
        path, data = self.make_file(1234)
        result = self.run_upload(path, "/zogate_pipeline/o.zip")
        self.assert_ok(result)
        meta = self.mock.entries[HOME_NS]["/zogate_pipeline/o.zip"]
        self.assertEqual(result.outputs, {
            "path_display": "/zogate_pipeline/o.zip",
            "id": meta["id"],
            "size": "1234",
            "content_hash": dropbox_hash(data),
        })


class UnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = load_upload_module()

    def test_content_hash_vectors(self):
        tmp = tempfile.mkdtemp()
        try:
            for size in (0, 1, 4 * MIB - 1, 4 * MIB, 4 * MIB + 1, 8 * MIB):
                data = os.urandom(size)
                path = os.path.join(tmp, "f")
                with open(path, "wb") as handle:
                    handle.write(data)
                self.assertEqual(self.up.dropbox_content_hash(path), dropbox_hash(data), size)
            self.assertEqual(dropbox_hash(b""), EMPTY_SHA256)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_api_arg_header_is_ascii(self):
        header = self.up.api_arg_header({"path": "/é/ビ\x7f.zip"})
        self.assertTrue(all(ord(ch) < 127 for ch in header))
        self.assertEqual(json.loads(header)["path"], "/é/ビ\x7f.zip")

    def test_write_outputs_uses_heredoc_for_multiline(self):
        tmp = tempfile.mkdtemp()
        try:
            path = os.path.join(tmp, "out")
            self.up.write_outputs(path, {"a": "simple", "b": "two\nlines", "c": None})
            with open(path, encoding="utf-8", newline="") as handle:
                text = handle.read()
            self.assertTrue(text.startswith("a=simple\nb<<ghadelimiter_"))
            self.assertEqual(parse_github_output(text), {"a": "simple", "b": "two\nlines", "c": ""})
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_correct_offset_shapes(self):
        co = self.up.correct_offset
        self.assertEqual(co({".tag": "incorrect_offset", "correct_offset": 5}), 5)
        self.assertEqual(co({".tag": "lookup_failed",
                             "lookup_failed": {".tag": "incorrect_offset", "correct_offset": 7}}), 7)
        self.assertIsNone(co({".tag": "lookup_failed", "lookup_failed": {".tag": "not_found"}}))
        self.assertIsNone(co({".tag": "path", "path": {".tag": "conflict"}}))
        self.assertIsNone(co("incorrect_offset"))

    def test_too_many_write_operations_shapes(self):
        tm = self.up._is_too_many_write_operations
        self.assertTrue(tm("too_many_write_operations/..", {".tag": "too_many_write_operations"}))
        self.assertTrue(tm("", {".tag": "path", "path": {".tag": "too_many_write_operations"}}))
        self.assertTrue(tm("path/too_many_write_operations/...", None))
        self.assertFalse(tm("path/conflict/file/..", {".tag": "path", "path": {".tag": "conflict"}}))
        self.assertFalse(tm("lookup_failed/closed/..", {".tag": "lookup_failed",
                                                        "lookup_failed": {".tag": "closed"}}))
        self.assertFalse(tm("", "too_many_write_operations"))

    def test_docs_match_verified_dropbox_behaviour(self):
        # The autorename number is not fixed ("document (2).txt" in the spec), and
        # root_namespace_id belongs to the account, not to the whole team.
        root = os.path.dirname(HERE)
        for name in ("README.md", "action.yml"):
            with open(os.path.join(root, name), encoding="utf-8") as handle:
                text = handle.read()
            with self.subTest(file=name):
                self.assertNotIn("saves the new one as", text)
                self.assertNotIn("The team space root namespace id", text)
                self.assertIn("path_display", text)
                self.assertNotIn("—", text)  # no em-dashes

    def test_parse_bool_is_strict(self):
        self.assertIs(self.up.parse_bool("x", "true", False), True)
        self.assertIs(self.up.parse_bool("x", "FALSE", True), False)
        self.assertIs(self.up.parse_bool("x", "", True), True)
        for bad in ("yes", "1", "t", "on"):
            with self.assertRaises(self.up.Fatal):
                self.up.parse_bool("x", bad, True)

    def test_retry_after_parsing(self):
        ra = self.up._retry_after_seconds
        self.assertEqual(ra({"Retry-After": "3"}, None), 3.0)
        self.assertEqual(ra({}, {"retry_after": 2}), 2.0)
        self.assertEqual(ra({"Retry-After": "99999"}, None), self.up.RETRY_AFTER_CAP_SECONDS)
        self.assertIsNone(ra({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, None))
        self.assertIsNone(ra({}, {"retry_after": True}))


if __name__ == "__main__":
    unittest.main()
