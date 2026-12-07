#!/usr/bin/env python3
"""Dropbox Large File Uploader v3.

Uploads one file of any size to Dropbox with an upload session, either into
the linked account's own folder (namespace 'home', the v2 behaviour) or into
the team space root (namespace 'team'), where team folders such as /pipeline
live.

Standard library only. Works on Python 3.8 or newer.

Inputs come from INPUT_* environment variables that action.yml sets
explicitly (composite actions do not create them on their own):

  INPUT_APP_KEY, INPUT_APP_SECRET, INPUT_REFRESH_TOKEN   (required)
  INPUT_FILE_PATH, INPUT_DROPBOX_PATH                    (required)
  INPUT_NAMESPACE          home | team             (default home)
  INPUT_ROOT_NAMESPACE_ID  digits, team mode only  (default: looked up)
  INPUT_MODE               add | overwrite         (default add)
  INPUT_AUTORENAME         true | false            (default true)
  INPUT_MUTE               true | false            (default false)
  INPUT_CHUNK_SIZE_MB      multiple of 4, 4..148   (default 64)

TEST-ONLY environment overrides. They exist so the test suite can point the
script at a local mock server and run fast. Do not set them in workflows:
  DROPBOX_API_BASE              replaces https://api.dropboxapi.com
  DROPBOX_CONTENT_BASE          replaces https://content.dropboxapi.com
  DROPBOX_OAUTH_URL             replaces https://api.dropbox.com/oauth2/token
  DROPBOX_CHUNK_BYTES           chunk size in bytes; skips the chunk_size_mb check
  DROPBOX_RETRY_BASE_SECONDS    first backoff delay (default 2 seconds)
  DROPBOX_HTTP_TIMEOUT_SECONDS  socket timeout for every request
"""

import base64
import hashlib
import http.client
import json
import os
import random
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

VERSION = "3.0.0"

DEFAULT_API_BASE = "https://api.dropboxapi.com"
DEFAULT_CONTENT_BASE = "https://content.dropboxapi.com"
DEFAULT_OAUTH_URL = "https://api.dropbox.com/oauth2/token"

TEST_OVERRIDES = (
    "DROPBOX_API_BASE",
    "DROPBOX_CONTENT_BASE",
    "DROPBOX_OAUTH_URL",
    "DROPBOX_CHUNK_BYTES",
    "DROPBOX_RETRY_BASE_SECONDS",
    "DROPBOX_HTTP_TIMEOUT_SECONDS",
)

MIB = 1024 * 1024
HASH_BLOCK_BYTES = 4 * MIB  # Dropbox content_hash block size: 4,194,304 bytes
MAX_ATTEMPTS = 5  # per request, the first try included
DEFAULT_RETRY_BASE_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 60.0
RETRY_AFTER_CAP_SECONDS = 300.0
RPC_TIMEOUT_SECONDS = 60.0
MAX_OFFSET_CORRECTIONS = 20

_SECRETS = []


class Fatal(Exception):
    """Stops the upload: the message is printed as an error and the exit code is 1."""


class ApiConflict(Exception):
    """HTTP 409 from a Dropbox endpoint. The caller decides whether it can recover."""

    def __init__(self, label, summary, error, ambiguous):
        Exception.__init__(self, "{}: {}".format(label, summary))
        self.label = label
        self.summary = summary or ""
        self.error = error
        # True when an earlier attempt of the same request failed in a way
        # that may still have been applied by Dropbox (network error, timeout, 5xx).
        self.ambiguous = ambiguous


class Config(object):
    pass


# --------------------------------------------------------------------------
# Logging. Everything goes to stdout so GitHub workflow commands work and
# the order of lines is kept. Every line passes through scrub().
# --------------------------------------------------------------------------

def add_secret(value):
    if value and value not in _SECRETS:
        _SECRETS.append(value)
        _SECRETS.sort(key=len, reverse=True)


def scrub(text):
    text = str(text)
    for secret in _SECRETS:
        text = text.replace(secret, "***")
    return text


def log(message):
    print(scrub(message), flush=True)


def _workflow_command(kind, message):
    message = scrub(message)
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print("::{}::{}".format(kind, message), flush=True)


def warn(message):
    _workflow_command("warning", message)


def report_error(message):
    _workflow_command("error", message)


def mib(num_bytes):
    return "{:.1f}".format(num_bytes / float(MIB))


def progress(done, total):
    log("uploaded {} / {} MiB".format(mib(done), mib(total)))


def _configure_stdio():
    # Paths can contain any Unicode character. Windows pipes default to a
    # legacy code page, so force UTF-8 and never crash on an odd character.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except Exception:
                pass


# --------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------

def _input(env, name):
    return env.get("INPUT_" + name.upper(), "").strip()


def parse_bool(name, value, default):
    if value == "":
        return default
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise Fatal("input '{}' must be 'true' or 'false', got '{}'".format(name, value))


def validate_dropbox_path(path):
    if not path.startswith("/"):
        raise Fatal("dropbox_path must start with '/', got '{}'".format(path))
    if path.endswith("/"):
        raise Fatal("dropbox_path must be a file path and must not end with '/', got '{}'".format(path))
    if "//" in path:
        raise Fatal("dropbox_path contains an empty folder name ('//'): '{}'".format(path))
    if any(ord(ch) < 32 for ch in path):
        raise Fatal("dropbox_path contains control characters such as a line break")


def read_config(env):
    cfg = Config()
    cfg.app_key = _input(env, "app_key")
    cfg.app_secret = _input(env, "app_secret")
    cfg.refresh_token = _input(env, "refresh_token")
    add_secret(cfg.app_secret)
    add_secret(cfg.refresh_token)
    cfg.file_path = _input(env, "file_path")
    cfg.dropbox_path = _input(env, "dropbox_path")

    missing = [name for name in ("app_key", "app_secret", "refresh_token", "file_path", "dropbox_path")
               if not getattr(cfg, name)]
    if missing:
        raise Fatal("missing required input(s): {}".format(", ".join(missing)))

    if not os.path.isfile(cfg.file_path):
        raise Fatal("file_path '{}' does not exist or is not a regular file (working directory: {})".format(
            cfg.file_path, os.getcwd()))
    validate_dropbox_path(cfg.dropbox_path)

    if "INPUT_NAMESPACE" in env and not _input(env, "namespace"):
        # action.yml passes 'home' when the input is left out, so an empty
        # value means it was set to something empty, such as an unset
        # variable. Defaulting to home then would send team uploads to the
        # account's own folder without any error.
        raise Fatal("input 'namespace' is empty; set it to 'home' or 'team'")
    cfg.namespace = (_input(env, "namespace") or "home").lower()
    if cfg.namespace not in ("home", "team"):
        raise Fatal("input 'namespace' must be 'home' or 'team', got '{}'".format(cfg.namespace))

    cfg.root_namespace_id = _input(env, "root_namespace_id")
    if cfg.root_namespace_id:
        if not cfg.root_namespace_id.isdigit():
            raise Fatal("input 'root_namespace_id' must be a number, got '{}'".format(cfg.root_namespace_id))
        if cfg.namespace != "team":
            raise Fatal("input 'root_namespace_id' is only used with namespace: team")

    cfg.mode = (_input(env, "mode") or "add").lower()
    if cfg.mode not in ("add", "overwrite"):
        raise Fatal("input 'mode' must be 'add' or 'overwrite', got '{}'".format(cfg.mode))

    cfg.autorename = parse_bool("autorename", _input(env, "autorename"), True)
    cfg.mute = parse_bool("mute", _input(env, "mute"), False)

    chunk_override = env.get("DROPBOX_CHUNK_BYTES", "").strip()  # test-only
    if chunk_override:
        try:
            cfg.chunk_bytes = int(chunk_override)
        except ValueError:
            raise Fatal("DROPBOX_CHUNK_BYTES must be a whole number of bytes")
        if cfg.chunk_bytes <= 0:
            raise Fatal("DROPBOX_CHUNK_BYTES must be positive")
    else:
        raw = _input(env, "chunk_size_mb") or "64"
        try:
            chunk_mb = int(raw)
        except ValueError:
            raise Fatal("input 'chunk_size_mb' must be a whole number, got '{}'".format(raw))
        if chunk_mb < 4 or chunk_mb > 148 or chunk_mb % 4 != 0:
            raise Fatal("input 'chunk_size_mb' must be a multiple of 4 between 4 and 148, got {}".format(chunk_mb))
        cfg.chunk_bytes = chunk_mb * MIB

    cfg.api_base = (env.get("DROPBOX_API_BASE") or DEFAULT_API_BASE).rstrip("/")  # test-only override
    cfg.content_base = (env.get("DROPBOX_CONTENT_BASE") or DEFAULT_CONTENT_BASE).rstrip("/")  # test-only override
    cfg.oauth_url = env.get("DROPBOX_OAUTH_URL") or DEFAULT_OAUTH_URL  # test-only override

    try:
        cfg.retry_base = float(env.get("DROPBOX_RETRY_BASE_SECONDS") or DEFAULT_RETRY_BASE_SECONDS)  # test-only
        timeout_override = env.get("DROPBOX_HTTP_TIMEOUT_SECONDS")  # test-only
        if timeout_override:
            cfg.rpc_timeout = cfg.content_timeout = float(timeout_override)
        else:
            cfg.rpc_timeout = RPC_TIMEOUT_SECONDS
            # A socket timeout, so it covers sending one whole chunk and
            # waiting for Dropbox to answer. 64 MiB chunks get 320 seconds.
            cfg.content_timeout = max(300.0, 5.0 * cfg.chunk_bytes / MIB)
    except ValueError:
        raise Fatal("DROPBOX_RETRY_BASE_SECONDS and DROPBOX_HTTP_TIMEOUT_SECONDS must be numbers")
    return cfg


# --------------------------------------------------------------------------
# Dropbox helpers
# --------------------------------------------------------------------------

def dropbox_content_hash(path):
    """Dropbox content_hash: SHA-256 over the SHA-256 digests of each 4 MiB block."""
    overall = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(HASH_BLOCK_BYTES)
            if not block:
                break
            overall.update(hashlib.sha256(block).digest())
    return overall.hexdigest()


def api_arg_header(arg):
    # HTTP headers must be ASCII. With ensure_ascii=True (the default) json.dumps
    # escapes every character outside printable ASCII as \uXXXX: all non-ASCII
    # characters and also DEL (0x7F), which Dropbox asks to be escaped too.
    return json.dumps(arg, ensure_ascii=True, separators=(",", ":"))


def _parse_error(body):
    text = body.decode("utf-8", "replace").strip() if body else ""
    summary = ""
    error = None
    try:
        obj = json.loads(text) if text else None
    except ValueError:
        obj = None
    if isinstance(obj, dict):
        error = obj.get("error")
        summary = obj.get("error_summary") or ""
        if not summary and isinstance(error, str):
            # OAuth endpoint style: {"error": "invalid_grant", "error_description": "..."}
            summary = error
            if obj.get("error_description"):
                summary += ": " + str(obj["error_description"])
        if not summary and isinstance(error, dict):
            summary = str(error.get(".tag") or "")
    return summary, error, text[:1000]


def _parse_json_body(body, label):
    try:
        text = body.decode("utf-8")
        if not text.strip():
            return None
        return json.loads(text)
    except ValueError:
        raise Fatal("{} returned a response that is not JSON".format(label))


def _is_expired_token(summary, error):
    if summary.startswith("expired_access_token"):
        return True
    return isinstance(error, dict) and error.get(".tag") == "expired_access_token"


def _is_too_many_write_operations(summary, error):
    """HTTP 409 too_many_write_operations: other writes into the same namespace
    are in progress and Dropbox asks for a retry. finish reports it either as
    {".tag": "too_many_write_operations"} (UploadSessionFinishError) or as
    {".tag": "path", "path": {".tag": "too_many_write_operations"}} (WriteError).
    """
    if summary.startswith(("too_many_write_operations", "path/too_many_write_operations")):
        return True
    if not isinstance(error, dict):
        return False
    if error.get(".tag") == "too_many_write_operations":
        return True
    inner = error.get("path")
    return (error.get(".tag") == "path" and isinstance(inner, dict)
            and inner.get(".tag") == "too_many_write_operations")


def _retry_after_seconds(headers, error):
    seconds = None
    value = headers.get("Retry-After") if headers is not None else None
    if value:
        try:
            seconds = float(value.strip())
        except ValueError:
            seconds = None  # an HTTP date; fall back to the error body or backoff
    if seconds is None and isinstance(error, dict):
        retry_after = error.get("retry_after")
        if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool):
            seconds = float(retry_after)
    if seconds is None:
        return None
    return max(0.0, min(seconds, RETRY_AFTER_CAP_SECONDS))


def _describe_exception(exc):
    if isinstance(exc, urllib.error.URLError) and getattr(exc, "reason", None) is not None:
        return "{}: {}".format(type(exc.reason).__name__, exc.reason)
    return "{}: {}".format(type(exc).__name__, exc)


def correct_offset(error):
    """Reads correct_offset from an incorrect_offset error.

    append_v2 answers {".tag": "incorrect_offset", "correct_offset": N}.
    finish answers {".tag": "lookup_failed", "lookup_failed": {".tag": "incorrect_offset", ...}}.
    """
    if not isinstance(error, dict):
        return None
    if error.get(".tag") == "lookup_failed":
        error = error.get("lookup_failed")
        if not isinstance(error, dict):
            return None
    if error.get(".tag") == "incorrect_offset":
        value = error.get("correct_offset")
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _session_gone(error):
    if not isinstance(error, dict) or error.get(".tag") != "lookup_failed":
        return False
    inner = error.get("lookup_failed")
    return isinstance(inner, dict) and inner.get(".tag") in ("not_found", "closed")


class Dropbox(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.access_token = None
        self.path_root = None  # Dropbox-API-Path-Root header value once set
        self.tokens_issued = 0

    def _post(self, url, headers, data, timeout):
        headers = dict(headers)
        headers["User-Agent"] = "dropbox-large-file-uploader/" + VERSION
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read()
            except Exception:
                body = b""
            return exc.code, exc.headers, body
        with response:
            return response.status, response.headers, response.read()

    def _request(self, label, url, data, timeout, headers, api=True):
        failures = 0
        refreshed = False
        ambiguous = False
        while True:
            request_headers = dict(headers)
            if api:
                request_headers["Authorization"] = "Bearer " + self.access_token
                if self.path_root:
                    request_headers["Dropbox-API-Path-Root"] = self.path_root
            try:
                status, response_headers, body = self._post(url, request_headers, data, timeout)
            except (OSError, http.client.HTTPException) as exc:
                # Includes timeouts, refused or reset connections and DNS errors.
                # The request may have reached Dropbox, so the outcome is unknown.
                ambiguous = True
                failures += 1
                reason = _describe_exception(exc)
                if failures >= MAX_ATTEMPTS:
                    raise Fatal("{} failed after {} attempts: {}".format(label, failures, reason))
                delay = self._backoff(failures)
                log("{}: network error ({}); retrying in {:.1f}s (attempt {}/{})".format(
                    label, reason, delay, failures + 1, MAX_ATTEMPTS))
                time.sleep(delay)
                continue

            if 200 <= status < 300:
                return _parse_json_body(body, label)

            summary, error, text = _parse_error(body)
            if api and status == 401 and _is_expired_token(summary, error) and not refreshed:
                refreshed = True
                log("{}: the access token expired; getting a new one and retrying".format(label))
                self.refresh()
                continue
            # A 409 too_many_write_operations is retried like a 429. If finish
            # had already appended its data, the retry gets incorrect_offset
            # and upload_file continues with an empty finish.
            contention = status == 409 and _is_too_many_write_operations(summary, error)
            if status == 429 or status >= 500 or contention:
                if status >= 500:
                    ambiguous = True
                failures += 1
                if failures >= MAX_ATTEMPTS:
                    raise Fatal("{} failed after {} attempts: HTTP {} {}".format(
                        label, failures, status, summary or text))
                delay = _retry_after_seconds(response_headers, error)
                source = "Retry-After"
                if delay is None:
                    delay = self._backoff(failures)
                    source = "backoff"
                log("{}: HTTP {} {}; retrying in {:.1f}s ({}, attempt {}/{})".format(
                    label, status, summary or "", delay, source, failures + 1, MAX_ATTEMPTS))
                time.sleep(delay)
                continue
            if status == 409:
                raise ApiConflict(label, summary or text, error, ambiguous)
            raise Fatal(self._describe_failure(label, status, summary, text))

    def _backoff(self, failures):
        delay = min(BACKOFF_CAP_SECONDS, self.cfg.retry_base * (2 ** (failures - 1)))
        return delay * random.uniform(0.5, 1.0)

    def _describe_failure(self, label, status, summary, text):
        message = "{} failed with HTTP {}: {}".format(label, status, summary or text or "(no details)")
        if label == "oauth2/token":
            message += (". Check the app_key, app_secret and refresh_token inputs"
                        " (DROPBOX_APP_KEY, DROPBOX_APP_SECRET, DROPBOX_REFRESH_TOKEN).")
        elif status == 401 and summary.startswith("missing_scope"):
            message += ". The Dropbox app is missing a permission scope."
            if label == "users/get_current_account":
                message += " Set the root_namespace_id input to skip this lookup."
        elif status == 401:
            message += ". The access token was rejected; the refresh token may have been revoked."
        elif status == 422:
            message += (". Dropbox rejected the Dropbox-API-Path-Root namespace;"
                        " check root_namespace_id or that the account belongs to the team.")
        return message

    def refresh(self):
        cfg = self.cfg
        basic = base64.b64encode("{}:{}".format(cfg.app_key, cfg.app_secret).encode("utf-8")).decode("ascii")
        add_secret(basic)
        data = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": cfg.refresh_token,
        }).encode("ascii")
        headers = {
            "Authorization": "Basic " + basic,
            "Content-Type": "application/x-www-form-urlencoded",
        }
        try:
            result = self._request("oauth2/token", cfg.oauth_url, data, cfg.rpc_timeout, headers, api=False)
        except ApiConflict as exc:
            raise Fatal("could not get a Dropbox access token: {}".format(exc.summary))
        token = result.get("access_token") if isinstance(result, dict) else None
        if not isinstance(token, str) or not token.strip():
            raise Fatal("could not get a Dropbox access token: the token endpoint answered without an"
                        " access_token. Check the app_key, app_secret and refresh_token inputs.")
        token = token.strip()
        # Mask first, before the token can show up anywhere else in the log.
        print("::add-mask::" + token, flush=True)
        add_secret(token)
        self.access_token = token
        self.tokens_issued += 1
        log("Got a Dropbox access token" + (" (refreshed)" if self.tokens_issued > 1 else ""))

    def rpc(self, endpoint, arg):
        # No-argument endpoints take the JSON body 'null' (what the official SDKs send).
        data = json.dumps(arg).encode("utf-8")
        return self._request(endpoint, self.cfg.api_base + "/2/" + endpoint, data,
                             self.cfg.rpc_timeout, {"Content-Type": "application/json"})

    def content(self, endpoint, arg, data):
        headers = {
            "Content-Type": "application/octet-stream",
            "Dropbox-API-Arg": api_arg_header(arg),
        }
        return self._request(endpoint, self.cfg.content_base + "/2/" + endpoint, data,
                             self.cfg.content_timeout, headers)


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------

def resolve_team_root(dbx):
    account = dbx.rpc("users/get_current_account", None)
    root_info = account.get("root_info") if isinstance(account, dict) else None
    if not isinstance(root_info, dict) or not root_info.get("root_namespace_id"):
        raise Fatal("users/get_current_account did not return root_info.root_namespace_id")
    root = str(root_info["root_namespace_id"])
    home = str(root_info.get("home_namespace_id") or "")
    log("Root namespace of this Dropbox account: {} (its own folder is namespace {})".format(
        root, home or "unknown"))
    if home and home == root:
        raise Fatal("namespace: team, but this Dropbox account has no team space root: its root namespace"
                    " ({}) is its own folder, so '/pipeline/...' would mean a folder inside the account's own"
                    " folder. Use the refresh token of an account on the team space, or namespace: home if"
                    " the account's own folder is really the destination.".format(root))
    return root


def preflight_team_folder(dbx, dropbox_path, root):
    """Makes sure the top-level folder of dropbox_path already exists in the team root.

    Without this check a typo such as /pipline/... would quietly create a new
    top-level folder in the team space.
    """
    parts = dropbox_path.split("/")
    if len(parts) < 3:
        raise Fatal("namespace 'team' needs dropbox_path inside an existing top-level team folder,"
                    " for example /pipeline/<project>/build.zip; got '{}'".format(dropbox_path))
    top = "/" + parts[1]
    try:
        meta = dbx.rpc("files/get_metadata", {"path": top})
    except ApiConflict as exc:
        if exc.summary.startswith("path/not_found"):
            raise Fatal("the top-level folder '{}' does not exist in the team space (root namespace {})."
                        " Refusing to upload, because that would create a new top-level folder in the team"
                        " space. Check the spelling of dropbox_path and that the Dropbox account behind the"
                        " refresh token is a member of that team folder.".format(top, root))
        raise Fatal("could not check the top-level folder '{}' in the team space: {}".format(top, exc.summary))
    tag = meta.get(".tag") if isinstance(meta, dict) else None
    if tag != "folder":
        raise Fatal("'{}' in the team space is a {}, not a folder".format(top, tag or "unknown item"))
    sharing = meta.get("sharing_info") if isinstance(meta.get("sharing_info"), dict) else {}
    shared_folder_id = sharing.get("shared_folder_id") or meta.get("shared_folder_id")
    display = meta.get("path_display") or top
    if sharing.get("no_access"):
        raise Fatal("this Dropbox account has no access to the team folder '{}'".format(display))
    if sharing.get("read_only"):
        raise Fatal("the team folder '{}' is read-only for this Dropbox account; ask a team admin"
                    " for edit access".format(display))
    if not shared_folder_id:
        # Team folders are shared folders. A plain folder here means the
        # paths resolved somewhere else, for example in the account's own
        # folder because root_namespace_id points at it.
        raise Fatal("'{}' is not a shared team folder for this Dropbox account (Dropbox reports no"
                    " shared_folder_id for it). namespace: team only uploads into team folders such as"
                    " /pipeline. Check root_namespace_id, the refresh token and dropbox_path.".format(display))
    if sharing.get("traverse_only"):
        warn("this Dropbox account can only traverse '{}'; the upload works only if it can edit the"
             " subfolder it writes into".format(display))
    log("Preflight OK: '{}' is a team folder (shared_folder_id {}) and is not read-only".format(
        display, shared_folder_id))


def _describe_finish_failure(exc, cfg, ambiguous):
    message = "files/upload_session/finish failed: {}".format(exc.summary)
    if "conflict" in exc.summary:
        message += (" (something already exists at '{}' and with mode '{}' and autorename '{}' Dropbox"
                    " will not replace or rename it)".format(
                        cfg.dropbox_path, cfg.mode, "true" if cfg.autorename else "false"))
    elif "no_write_permission" in exc.summary:
        message += " (this Dropbox account cannot write to that folder)"
    elif "insufficient_space" in exc.summary:
        message += " (the Dropbox account or team is out of space)"
    elif ambiguous and _session_gone(exc.error):
        message += (" (an earlier attempt failed without an answer and may have saved the file under a"
                    " different name; check the destination folder)")
    return message


def _resume_offset(exc, offset, size, corrections):
    correct = correct_offset(exc.error)
    if correct is None:
        raise Fatal("{} failed: {}".format(exc.label, exc.summary))
    if correct < 0 or correct > size:
        raise Fatal("{}: Dropbox reports offset {}, which is outside the file ({} bytes)".format(
            exc.label, correct, size))
    corrections += 1
    if corrections > MAX_OFFSET_CORRECTIONS:
        raise Fatal("{}: too many offset corrections, giving up".format(exc.label))
    log("{}: Dropbox already has {} bytes of this upload (we sent from offset {}); continuing from there".format(
        exc.label, correct, offset))
    return correct, corrections


def recover_finished_upload(dbx, cfg, size, local_hash):
    """After a finish call failed without an answer, its retry can find the
    session gone because the first call did commit the file. Look for it."""
    log("files/upload_session/finish: an earlier attempt may have completed before the connection"
        " failed; checking '{}'".format(cfg.dropbox_path))
    try:
        meta = dbx.rpc("files/get_metadata", {"path": cfg.dropbox_path})
    except ApiConflict:
        return None
    if (isinstance(meta, dict) and meta.get(".tag") == "file" and meta.get("size") == size
            and meta.get("content_hash") == local_hash):
        log("found the uploaded file at '{}'; the upload is complete".format(meta.get("path_display")))
        return meta
    return None


def upload_file(dbx, cfg, size, local_hash):
    chunk = cfg.chunk_bytes
    # Offset of the last chunk. finish carries [last_start, size); start and
    # append_v2 carry everything before it, one chunk per call.
    last_start = ((size - 1) // chunk) * chunk if size > 0 else 0
    commit = {
        "path": cfg.dropbox_path,
        "mode": cfg.mode,
        "autorename": cfg.autorename,
        "mute": cfg.mute,
        "strict_conflict": False,
    }
    with open(cfg.file_path, "rb") as handle:
        def read(offset, length):
            if length == 0:
                return b""
            handle.seek(offset)
            data = handle.read(length)
            if len(data) != length:
                raise Fatal("could not read {} bytes at offset {} of '{}'; did the file change during the"
                            " upload?".format(length, offset, cfg.file_path))
            return data

        first = min(chunk, last_start)
        started = dbx.content("files/upload_session/start", {"close": False}, read(0, first))
        session_id = started.get("session_id") if isinstance(started, dict) else None
        if not session_id:
            raise Fatal("files/upload_session/start did not return a session_id")
        offset = first
        if first:
            progress(offset, size)

        corrections = 0
        # True once any finish attempt failed without an answer. It must
        # survive the offset correction below, which starts a new request:
        # a finish that committed the file can be followed by incorrect_offset
        # and then closed or not_found for the empty finish that comes next.
        finish_ambiguous = False
        while True:
            if offset < last_start:
                length = min(chunk, last_start - offset)
                arg = {"cursor": {"session_id": session_id, "offset": offset}, "close": False}
                try:
                    dbx.content("files/upload_session/append_v2", arg, read(offset, length))
                except ApiConflict as exc:
                    offset, corrections = _resume_offset(exc, offset, size, corrections)
                    continue
                offset += length
                progress(offset, size)
                continue

            arg = {"cursor": {"session_id": session_id, "offset": offset}, "commit": commit}
            try:
                meta = dbx.content("files/upload_session/finish", arg, read(offset, size - offset))
            except ApiConflict as exc:
                finish_ambiguous = finish_ambiguous or exc.ambiguous
                if correct_offset(exc.error) is not None:
                    offset, corrections = _resume_offset(exc, offset, size, corrections)
                    continue
                if finish_ambiguous and _session_gone(exc.error):
                    meta = recover_finished_upload(dbx, cfg, size, local_hash)
                    if meta is not None:
                        return meta
                raise Fatal(_describe_finish_failure(exc, cfg, finish_ambiguous))
            progress(size, size)
            return meta


def verify_upload(meta, size, local_hash):
    if not isinstance(meta, dict):
        raise Fatal("files/upload_session/finish did not return file metadata")
    if meta.get("size") != size:
        raise Fatal("size check failed: Dropbox reports {} bytes for '{}' but the local file has {} bytes".format(
            meta.get("size"), meta.get("path_display"), size))
    if meta.get("content_hash") != local_hash:
        raise Fatal("content hash check failed for '{}': Dropbox reports {} but the local file hashes to {}."
                    " The copy in Dropbox may be damaged.".format(
                        meta.get("path_display"), meta.get("content_hash"), local_hash))


def write_outputs(path, outputs):
    if not path:
        return
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        for name, value in outputs.items():
            value = "" if value is None else str(value)
            if "\n" in value or "\r" in value:
                delimiter = "ghadelimiter_" + uuid.uuid4().hex
                while delimiter in value:
                    delimiter = "ghadelimiter_" + uuid.uuid4().hex
                handle.write("{}<<{}\n{}\n{}\n".format(name, delimiter, value, delimiter))
            else:
                handle.write("{}={}\n".format(name, value))


def run(env):
    cfg = read_config(env)
    size = os.path.getsize(cfg.file_path)
    where = "team space" if cfg.namespace == "team" else "account's own folder"
    log("Dropbox Large File Uploader v{}".format(VERSION))
    log("Uploading '{}' ({} bytes, {} MiB) to '{}' in the {} (mode {}, autorename {}, {:g} MiB chunks)".format(
        cfg.file_path, size, mib(size), cfg.dropbox_path, where, cfg.mode,
        "true" if cfg.autorename else "false", round(cfg.chunk_bytes / float(MIB), 2)))
    for name in TEST_OVERRIDES:
        if env.get(name):
            log("note: test-only override {} is set".format(name))

    # Credentials and the team folder are checked before hashing, so a bad
    # secret or a path typo fails in seconds instead of after reading the file.
    dbx = Dropbox(cfg)
    dbx.refresh()
    if cfg.namespace == "team":
        if cfg.root_namespace_id:
            root = cfg.root_namespace_id
            log("Root namespace: {} (from the root_namespace_id input)".format(root))
        else:
            root = resolve_team_root(dbx)
        # Sent on every call from here on, content calls included, so paths
        # resolve against the team space root instead of the account's own folder.
        dbx.path_root = json.dumps({".tag": "root", "root": root})
        preflight_team_folder(dbx, cfg.dropbox_path, root)

    local_hash = dropbox_content_hash(cfg.file_path)
    log("Local content hash: {}".format(local_hash))

    meta = upload_file(dbx, cfg, size, local_hash)
    verify_upload(meta, size, local_hash)

    final_path = meta.get("path_display") or ""
    write_outputs(env.get("GITHUB_OUTPUT"), {
        "path_display": final_path,
        "id": meta.get("id") or "",
        "size": meta.get("size"),
        "content_hash": meta.get("content_hash"),
    })
    if (meta.get("path_lower") or final_path.lower()) != cfg.dropbox_path.lower():
        warn("Dropbox saved the file as '{}' instead of '{}' (autorename: a different file already existed"
             " at the requested path)".format(final_path, cfg.dropbox_path))
    log("Success: uploaded {} bytes to the Dropbox {}: {}".format(size, where, final_path))


def main():
    _configure_stdio()
    try:
        run(os.environ)
        return 0
    except Fatal as exc:
        report_error(str(exc))
    except ApiConflict as exc:
        report_error("{} failed: {}".format(exc.label, exc.summary))
    except Exception as exc:
        log(traceback.format_exc())
        report_error("unexpected error: {}: {}".format(type(exc).__name__, exc))
    return 1


if __name__ == "__main__":
    sys.exit(main())
