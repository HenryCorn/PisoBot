"""Opt-in AWS WAF silent-challenge token minter scoped strictly to www.openrent.co.uk.

Off unless OPENRENT_WAF_BROWSER=1. Tries plain HTTP first when no fresh token is cached and
launches headless Chromium over loopback CDP only reactively when OpenRent serves an AWS WAF
silent JS challenge, caching the aws-waf-token cookie on disk for 14 minutes.
"""
import base64
from contextlib import contextmanager
import gzip
import json
import logging
import math
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

from . import cache, net

log = logging.getLogger(__name__)

HOST = "www.openrent.co.uk"
MINT_URL = f"https://{HOST}/properties-to-rent/oxford-circus"
COOKIE_NAME = "aws-waf-token"
CACHE_NS = "orent_waf"
CACHE_KEY = "token"
TOKEN_TTL_S = 840
MINT_COOLDOWN_S = 120
CDP_TIMEOUT_S = 20
DEFAULT_CHROMIUM_BIN = "/usr/lib/chromium/chromium"
DEBIAN_CHANGELOG = "/usr/share/doc/chromium/changelog.Debian.gz"

_lock = threading.Lock()
_last_mint_at = None
_mints_total = 0
_last_mint_success = None
_cycle_local = threading.local()
_ua_major = None


def enabled():
    return os.environ.get("OPENRENT_WAF_BROWSER", "").strip() == "1"


def chromium_bin():
    binary = (os.environ.get("OPENRENT_CHROMIUM_BIN") or "").strip() or DEFAULT_CHROMIUM_BIN
      # Debian's /usr/bin/chromium shell wrapper injects broken headless GLES flags.
    if os.path.abspath(binary) == "/usr/bin/chromium":
        raise net.FetchBlocked(
            "OPENRENT_CHROMIUM_BIN=/usr/bin/chromium is unsupported; use /usr/lib/chromium/chromium")
    return binary


def _browser_ua():
    global _ua_major
    if _ua_major is None:
        major = "154"
        try:
            with gzip.open(DEBIAN_CHANGELOG, "rt", encoding="utf-8", errors="replace") as fh:
                match = re.search(r"\((?:\d+:)?(\d+)\.", fh.readline())
                if match:
                    major = match[1]
        except OSError:
            pass
        _ua_major = major
      # AWS WAF challenge.js cross-checks navigator.userAgent against Linux navigator.platform
      # and userAgentData brands; net.UA's Windows/Chrome-141 string trips Bot Control inside
      # Linux Chromium, whereas the resulting aws-waf-token cookie works under net.UA in requests.
    return (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            f"(KHTML, like Gecko) Chrome/{_ua_major}.0.0.0 Safari/537.36")


def _cdp_timeout(default=CDP_TIMEOUT_S):
    raw = (os.environ.get("OPENRENT_WAF_TIMEOUT_S") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


@contextmanager
def cycle():
    depth = getattr(_cycle_local, "depth", 0)
    if depth == 0:
        _cycle_local.mints = 0
    _cycle_local.depth = depth + 1
    try:
        yield
    finally:
        _cycle_local.depth = depth
        if depth == 0:
            _cycle_local.mints = 0


def reset_state():
    """Clear process-local cooldown and cycle counters (for tests)."""
    global _last_mint_at, _mints_total, _last_mint_success
    with _lock:
        _last_mint_at = None
        _mints_total = 0
        _last_mint_success = None
    _cycle_local.depth = 0
    _cycle_local.mints = 0


def metrics_snapshot():
    with _lock:
        return {"mints_total": _mints_total, "last_mint_success": _last_mint_success}


def _record_mint_result(success):
    global _last_mint_success
    with _lock:
        _last_mint_success = bool(success)


def _ws_send(sock, opcode, payload):
    mask = os.urandom(4)
      # Client-to-server RFC 6455 frames must be masked.
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    n = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    sock.sendall(bytes(header) + mask + masked)


def ws_call(ws_url, method, params=None, msg_id=1, deadline=None):
    match = re.fullmatch(r"ws://127\.0\.0\.1:(\d+)(/.*)", (ws_url or "").strip())
    if not match:
        raise ValueError("CDP WebSocket URL must use ws://127.0.0.1:<port>/...")
    port, path = int(match[1]), match[2]
    if not 1 <= port <= 65535:
        raise ValueError("Invalid CDP WebSocket port")

    def remaining():
        if deadline is None:
            return 5.0
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("CDP deadline exceeded")
        return left

    with socket.create_connection(("127.0.0.1", port), timeout=remaining()) as sock:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.settimeout(remaining())
        sock.sendall(handshake)

        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            if len(buf) > 65536:
                raise ValueError("CDP WebSocket handshake header too large")
            sock.settimeout(remaining())
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("CDP WebSocket closed during handshake")
            buf.extend(chunk)
        head, rest = bytes(buf).split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n", 1)[0]
        if not status_line.startswith(b"HTTP/1.1 101"):
            raise ValueError(f"CDP WebSocket upgrade rejected: {status_line.decode('latin1', 'replace')}")

        request = {"id": msg_id, "method": method}
        if params is not None:
            request["params"] = params
        sock.settimeout(remaining())
        _ws_send(sock, 0x1, json.dumps(request).encode("utf-8"))

        data = bytearray(rest)

        def recv_exact(count):
            while len(data) < count:
                sock.settimeout(remaining())
                chunk = sock.recv(65536)
                if not chunk:
                    raise EOFError("CDP WebSocket closed before frame completed")
                data.extend(chunk)
            out = bytes(data[:count])
            del data[:count]
            return out

        fragments = []
        reading = False
        while True:
            b0, b1 = recv_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", recv_exact(8))[0]
            if length > 16 * 1024 * 1024:
                raise ValueError("CDP WebSocket frame too large")
            if masked:
                mask = recv_exact(4)
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(recv_exact(length)))
            else:
                payload = recv_exact(length)

            if opcode == 0x8:
                raise EOFError("CDP WebSocket closed by browser")
            if opcode == 0x9:
                sock.settimeout(remaining())
                _ws_send(sock, 0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                fragments = [payload]
                reading = True
            elif opcode == 0x0:
                if not reading:
                    raise ValueError("Unexpected WebSocket continuation frame")
                fragments.append(payload)
            else:
                continue

            if fin:
                raw = b"".join(fragments)
                fragments = []
                reading = False
                obj = json.loads(raw.decode("utf-8"))
                if obj.get("id") == msg_id:
                    if "error" in obj:
                        raise RuntimeError(f"CDP {method} failed: {obj['error']}")
                    return obj


def mint_token(timeout=None):
    if timeout is None:
        timeout = _cdp_timeout()
    binary = chromium_bin()
    tmp = tempfile.mkdtemp(prefix="pisobot-orent-")
    env = os.environ.copy()
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    env.update({
        "HOME": tmp,
        "XDG_CONFIG_HOME": tmp,
        "XDG_CACHE_HOME": tmp,
    })
    cmd = [
        binary,
        "--headless=new",
        "--disable-blink-features=AutomationControlled",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--password-store=basic",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-debugging-port=0",
        f"--user-agent={_browser_ua()}",
        f"--user-data-dir={tmp}",
        MINT_URL,
    ]
    proc = None
    started = time.monotonic()
    deadline = started + timeout
    try:
        try:
            proc = subprocess.Popen(
                cmd, env=env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as ex:
            raise net.FetchBlocked(f"OpenRent WAF browser launch failed ({binary}): {ex}") from ex

        port_file = os.path.join(tmp, "DevToolsActivePort")
        ws_url = None
        while time.monotonic() < deadline:
            if os.path.exists(port_file):
                try:
                    with open(port_file, encoding="utf-8") as f:
                        lines = [line.strip() for line in f.read().splitlines() if line.strip()]
                except OSError:
                    lines = []
                if len(lines) >= 2 and lines[0].isdigit() and lines[1].startswith("/devtools/"):
                    ws_url = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
                    break
            if proc.poll() is not None:
                raise net.FetchBlocked(
                    f"OpenRent WAF browser exited before DevTools ready (rc={proc.returncode})")
            time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))

        if not ws_url:
            raise net.FetchBlocked("OpenRent WAF browser timed out waiting for DevToolsActivePort")

        msg_id = 0
        polls = 0
        cookie_names = set()
        while time.monotonic() < deadline:
            msg_id += 1
            try:
                res = ws_call(ws_url, "Storage.getCookies", msg_id=msg_id, deadline=deadline)
            except (OSError, EOFError, ValueError, RuntimeError) as ex:
                if time.monotonic() >= deadline or proc.poll() is not None:
                    raise net.FetchBlocked(f"OpenRent WAF CDP failed: {ex}") from ex
                time.sleep(min(0.2, max(0.01, deadline - time.monotonic())))
                continue
            polls += 1
            for cookie in (res.get("result") or {}).get("cookies") or []:
                domain = (cookie.get("domain") or "").lstrip(".").lower()
                if domain == HOST or domain == "openrent.co.uk" or domain.endswith(".openrent.co.uk"):
                    cname = cookie.get("name")
                    if isinstance(cname, str) and cname:
                        cookie_names.add(cname[:40])
                    if (cname == COOKIE_NAME
                            and isinstance(cookie.get("value"), str) and cookie["value"]):
                        log.info("openrent_waf_mint ok=1 dt=%.2fs", time.monotonic() - started)
                        return cookie["value"]
            if proc.poll() is not None:
                raise net.FetchBlocked(
                    f"OpenRent WAF browser exited without minting token (rc={proc.returncode})")
            time.sleep(min(0.25, max(0.01, deadline - time.monotonic())))

        page_url, page_title = _cdp_page_state(ws_url, msg_id + 1)
        elapsed = time.monotonic() - started
        log.warning(
            "openrent_waf_mint ok=0 dt=%.2fs polls=%d url=%s title=%r cookies=%s",
            elapsed, polls, page_url, page_title, ",".join(sorted(cookie_names)) or "-",
        )
        raise net.FetchBlocked(
            f"OpenRent WAF token mint timed out after {timeout}s "
            f"(polls={polls}, url={page_url}, title={page_title!r})"
        )
    finally:
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        shutil.rmtree(tmp, ignore_errors=True)


def _cdp_page_state(ws_url, msg_id):
    """Best-effort sanitized page URL/title when minting times out (never queries or cookie values)."""
    try:
        res = ws_call(ws_url, "Target.getTargets", msg_id=msg_id, deadline=time.monotonic() + 0.75)
        targets = (res.get("result") or {}).get("targetInfos") or []
        page_target = next((t for t in targets if t.get("type") == "page"), None)
        if not page_target:
            return "no-page", ""
        raw_url = str(page_target.get("url") or "")
        if raw_url.startswith("chrome-error://"):
            clean_url = "chrome-error"
        elif raw_url.startswith("about:"):
            clean_url = raw_url.split("?", 1)[0][:32]
        else:
            parts = urlsplit(raw_url)
            host = (parts.hostname or "").lower()
            if host == HOST or host == "openrent.co.uk" or host.endswith(".openrent.co.uk"):
                clean_url = f"{parts.scheme}://{host}{parts.path}"[:80]
            elif host:
                clean_url = f"{parts.scheme}://{host}"[:60]
            else:
                clean_url = "unknown"
        title = re.sub(r"\s+", " ", str(page_target.get("title") or "")).strip()[:60]
        return clean_url, title
    except Exception:
        return "unavailable", ""


def _is_captcha(error):
    response = getattr(error, "response", None)
    if response is None:
        return False
    action = (response.headers.get("x-amzn-waf-action") or "").strip().lower()
    return response.status_code == 405 or action == "captcha"


def _is_challenge(error):
    if _is_captcha(error):
        return False
    response = getattr(error, "response", None)
    if response is None:
        return False
    action = (response.headers.get("x-amzn-waf-action") or "").strip().lower()
    if response.status_code == 202 or action == "challenge":
        return True
    return response.status_code < 300 and bool(
        re.search(r"awswaf\.com|window\.gokuProps", response.text or "", re.I)
    )


def _set_session_cookie(token):
    for cookie in list(net.session.cookies):
        if cookie.name == COOKIE_NAME and (cookie.domain or "").lstrip(".").lower().endswith("openrent.co.uk"):
            net.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
    if token:
        net.session.cookies.set(COOKIE_NAME, token, domain=HOST, path="/")


def _cached_token():
    now = time.time()
    entry = cache.get(CACHE_NS, CACHE_KEY)
    if not isinstance(entry, dict):
        return None, False
    token = entry.get("token")
    minted_at = entry.get("minted_at")
    if (not isinstance(token, str) or not token
            or type(minted_at) not in (int, float) or not math.isfinite(minted_at)):
        return None, False
    return token, minted_at <= now + 60 and (now - minted_at) < TOKEN_TTL_S


def _store_token(token):
    cache.put(CACHE_NS, CACHE_KEY, {"token": token, "minted_at": float(time.time())})
    cache.save()
    _set_session_cookie(token)


def _evict_token():
    namespace = cache._load().get(CACHE_NS)
    if isinstance(namespace, dict) and CACHE_KEY in namespace:
        namespace.pop(CACHE_KEY, None)
        cache.save()
    _set_session_cookie(None)


def _claim_mint_slot():
    global _last_mint_at, _mints_total
    if getattr(_cycle_local, "mints", 0) >= 1:
        return False
    now = time.monotonic()
    with _lock:
        if _last_mint_at is not None and (now - _last_mint_at) < MINT_COOLDOWN_S:
            return False
        _last_mint_at = now
        _mints_total += 1
    _cycle_local.mints = getattr(_cycle_local, "mints", 0) + 1
    return True


def page(url, **kw):
    if not enabled() or urlsplit(url).hostname != HOST:
        return net.page(url, **kw)

    token, fresh = _cached_token()
    if fresh or (token and getattr(_cycle_local, "mints", 0) >= 1):
        _set_session_cookie(token)
    else:
        # Try plain HTTP first when the cached token expired (e.g. after downtime): OpenRent
        # serves 200 directly whenever its silent WAF challenge is inactive, where eager minting
        # would hang waiting for an aws-waf-token cookie that is never issued.
        _evict_token()

    try:
        return net.page(url, **kw)
    except net.FetchBlocked as ex:
        _evict_token()
        if not _is_challenge(ex):
            raise
        if not _claim_mint_slot():
            reason = "cycle_cap" if getattr(_cycle_local, "mints", 0) >= 1 else "cooldown"
            log.info("openrent_waf_mint skipped=%s", reason)
            raise
        try:
            minted = mint_token()
        except Exception:
            _record_mint_result(False)
            raise
        _record_mint_result(True)
        _store_token(minted)
        net.clear_cooldown(HOST)
        try:
            return net.page(url, **kw)
        except net.FetchBlocked:
            _evict_token()
            raise
