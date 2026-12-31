import os
import sys
import json
import logging
import time
from collections import OrderedDict
from threading import RLock
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer
import httpx

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("failover")

PRIMARY_URL = os.getenv("PRIMARY_URL")
if not PRIMARY_URL:
    raise ValueError("PRIMARY_URL environment variable is required")

SECONDARY_URL = os.getenv("SECONDARY_URL")
if not SECONDARY_URL:
    raise ValueError("SECONDARY_URL environment variable is required")

PORT_STR = os.getenv("PORT")
if not PORT_STR:
    raise ValueError("PORT environment variable is required")
try:
    PORT = int(PORT_STR)
except ValueError:
    raise ValueError(f"Invalid PORT environment variable: {PORT_STR}")

BACKEND_TIMEOUT_STR = os.getenv("BACKEND_TIMEOUT")
if BACKEND_TIMEOUT_STR:
    try:
        BACKEND_TIMEOUT = float(BACKEND_TIMEOUT_STR)
    except ValueError:
        raise ValueError(f"Invalid BACKEND_TIMEOUT environment variable: {BACKEND_TIMEOUT_STR}")
else:
    BACKEND_TIMEOUT = 90.0

FALLBACK_TIMEOUT = float(os.getenv("FALLBACK_TIMEOUT", str(BACKEND_TIMEOUT)))
RESPONSE_GRACE = float(os.getenv("RESPONSE_GRACE", "5"))
MAX_BODY = int(os.getenv("MAX_BODY", str(2 * 1024 * 1024)))
MAX_HOST_CACHE = int(os.getenv("MAX_HOST_CACHE", "100"))

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

# Per-host backend preference cache, fixed size to bound memory.
host_backend_pref = OrderedDict()  # host -> "primary" | "secondary"
cache_lock = RLock()

def backend_order(host):
    with cache_lock:
        pref = host_backend_pref.get(host, "primary")
    if pref == "secondary":
        return ("secondary", "primary")
    return ("primary", "secondary")

def remember_backend(host, backend):
    with cache_lock:
        if host in host_backend_pref:
            del host_backend_pref[host]
        host_backend_pref[host] = backend
        if len(host_backend_pref) > MAX_HOST_CACHE:
            host_backend_pref.popitem(last=False)

def target_host(payload):
    url = payload.get("url")
    if isinstance(url, str):
        from urllib.parse import urlparse
        return urlparse(url).hostname or url
    return "unknown"

def timeout_for(payload, default_seconds):
    max_timeout_ms = payload.get("maxTimeout")
    if isinstance(max_timeout_ms, (int, float)) and max_timeout_ms > 0:
        requested = float(max_timeout_ms) / 1000.0
        return min(requested + RESPONSE_GRACE, default_seconds)
    return default_seconds

def backend_body(payload, cap_seconds):
    payload = dict(payload)
    max_timeout_ms = payload.get("maxTimeout")
    if isinstance(max_timeout_ms, (int, float)) and max_timeout_ms > 0:
        payload["maxTimeout"] = int(min(max_timeout_ms / 1000.0, cap_seconds) * 1000)
    return json.dumps(payload, separators=(",", ":")).encode()

def prepare_backend_request(payload, incoming_headers, cap_seconds):
    body = backend_body(payload, cap_seconds)
    outgoing_headers = {
        key: value for key, value in incoming_headers.items()
        if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() != "content-length"
    }
    outgoing_headers["Content-Type"] = "application/json"
    return body, outgoing_headers


class FailoverHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health" or path == "/":
            self.send_json(200, {
                "status": "ok",
                "message": "Solver Failover Proxy Ready",
                "primary": PRIMARY_URL,
                "secondary": SECONDARY_URL,
            })
            return
        self.send_json(404, {"status": "error", "message": "Not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/v1":
            self.send_json(404, {"status": "error", "message": "Not found"})
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"status": "error", "message": "Invalid Content-Length"})
            return
        if content_length <= 0:
            self.send_json(400, {"status": "error", "message": "Request body is required"})
            return
        if content_length > MAX_BODY:
            self.send_json(413, {"status": "error", "message": "Request body too large"})
            return

        body = self.rfile.read(content_length)
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            self.send_json(400, {"status": "error", "message": "Request body must be JSON"})
            return
        if not isinstance(payload, dict):
            self.send_json(400, {"status": "error", "message": "Request body must be a JSON object"})
            return

        forwarded_headers = {
            key: value for key, value in self.headers.items()
            if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() != "content-length"
        }
        forwarded_headers["Content-Type"] = "application/json"
        host = target_host(payload)
        
        first_backend, second_backend = backend_order(host)
        
        first_url = PRIMARY_URL if first_backend == "primary" else SECONDARY_URL
        first_timeout = timeout_for(payload, BACKEND_TIMEOUT if first_backend == "primary" else FALLBACK_TIMEOUT)

        second_url = PRIMARY_URL if second_backend == "primary" else SECONDARY_URL
        second_timeout = timeout_for(payload, BACKEND_TIMEOUT if second_backend == "primary" else FALLBACK_TIMEOUT)

        log.info(
            "request host=%s first_backend=%s(timeout=%.1fs) second_backend=%s(timeout=%.1fs)",
            host, first_backend, first_timeout, second_backend, second_timeout,
        )

        first = self.forward_request(host, first_backend, first_url, body, forwarded_headers, first_timeout)
        if first["success"]:
            remember_backend(host, first_backend)
            log.info(
                "host=%s chosen=%s success=True duration=%.1fs (preferred updated)",
                host, first_backend, first.get("duration", 0),
            )
            self.send_backend_response(first)
            return

        log.warning(
            "host=%s first=%s failed reason=%s duration=%.1fs; trying second=%s",
            host, first_backend, first["reason"], first.get("duration", 0), second_backend,
        )
        second = self.forward_request(host, second_backend, second_url, body, forwarded_headers, second_timeout)

        if second["success"]:
            remember_backend(host, second_backend)
            log.info(
                "host=%s chosen=%s success=True duration=%.1fs (preferred updated, after first failed)",
                host, second_backend, second.get("duration", 0),
            )
            self.send_backend_response(second)
            return

        log.error(
            "host=%s both failed first=%s(%s duration=%.1fs) second=%s(%s duration=%.1fs)",
            host, first_backend, first["reason"], first.get("duration", 0),
            second_backend, second["reason"], second.get("duration", 0),
        )
        self.send_json(504, {
            "status": "error",
            "message": "Both solver backends timed out or failed",
            "primary_error": first["reason"] if first_backend == "primary" else second["reason"],
            "secondary_error": second["reason"] if second_backend == "secondary" else first["reason"],
        })

    def forward_request(self, host, name, target_url, body, headers, timeout_seconds):
        started = time.monotonic()
        try:
            timeout = httpx.Timeout(
                timeout_seconds,
                connect=min(10.0, timeout_seconds),
                write=min(10.0, timeout_seconds),
                pool=min(10.0, timeout_seconds),
            )
            payload = json.loads(body)
            outgoing_body = backend_body(payload, timeout_seconds)
            with httpx.Client(timeout=timeout, follow_redirects=True) as client:
                response = client.post(target_url, content=outgoing_body, headers=headers)
            elapsed = time.monotonic() - started
            content = response.content
            try:
                data = json.loads(content)
            except Exception:
                data = None

            solver_error = not isinstance(data, dict) or data.get("status") == "error"
            solution = data.get("solution") if isinstance(data, dict) else None
            cookies = solution.get("cookies") if isinstance(solution, dict) else None
            has_cookies = isinstance(cookies, (list, dict)) and len(cookies) > 0
            empty_cookies = not has_cookies
            success = (
                response.status_code == 200
                and isinstance(data, dict)
                and data.get("status") == "ok"
                and not empty_cookies
            )
            retryable = (
                response.status_code in (408, 429)
                or response.status_code >= 500
                or solver_error
                or empty_cookies
            )
            if solver_error:
                reason = "solver_error"
            elif empty_cookies:
                reason = "empty_cookies"
            else:
                reason = f"http_{response.status_code}"
            cookie_count = len(cookies) if isinstance(cookies, (list, dict)) else 0
            log.info(
                "host=%s backend=%s status=%s success=%s retryable=%s cookies=%s duration=%.1fs",
                host, name, response.status_code, success, retryable, cookie_count, elapsed,
            )
            return {
                "status": response.status_code,
                "content": content,
                "content_type": response.headers.get("content-type", "application/json"),
                "success": success,
                "retryable": retryable,
                "reason": reason,
                "duration": elapsed,
            }
        except httpx.TimeoutException as exc:
            elapsed = time.monotonic() - started
            reason = f"timeout: {type(exc).__name__}"
            log.warning("host=%s backend=%s timeout duration=%.1fs", host, name, elapsed)
            return {
                "status": None, "content": b"", "content_type": "application/json",
                "success": False, "retryable": True, "reason": reason,
                "duration": elapsed,
            }
        except httpx.HTTPError as exc:
            elapsed = time.monotonic() - started
            reason = f"transport: {type(exc).__name__}"
            log.warning("host=%s backend=%s transport_error=%s duration=%.1fs", host, name, type(exc).__name__, elapsed)
            return {
                "status": None, "content": b"", "content_type": "application/json",
                "success": False, "retryable": True, "reason": reason,
                "duration": elapsed,
            }
        except Exception as exc:
            elapsed = time.monotonic() - started
            reason = f"unexpected: {type(exc).__name__}"
            log.exception("host=%s backend=%s unexpected_error duration=%.1fs", host, name, elapsed)
            return {
                "status": None, "content": b"", "content_type": "application/json",
                "success": False, "retryable": True, "reason": reason,
                "duration": elapsed,
            }

    def send_backend_response(self, result):
        status = result["status"] or 502
        content = result["content"] or json.dumps(
            {"status": "error", "message": result["reason"]}
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", result["content_type"])
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "origin")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        try:
            self.wfile.write(content)
        except BrokenPipeError:
            log.warning("client disconnected before backend response was written")

    def send_json(self, status, payload):
        content = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "origin")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        try:
            self.wfile.write(content)
        except BrokenPipeError:
            log.warning("client disconnected before JSON response was written")

    def log_message(self, format_string, *args):
        log.info("client=%s %s", self.client_address[0], format_string % args)


if __name__ == "__main__":
    log.info(
        "starting port=%d primary=%s secondary=%s backend_timeout=%.1fs fallback_timeout=%.1fs response_grace=%.1fs max_host_cache=%d",
        PORT, PRIMARY_URL, SECONDARY_URL, BACKEND_TIMEOUT, FALLBACK_TIMEOUT, RESPONSE_GRACE, MAX_HOST_CACHE,
    )
    server = ThreadingHTTPServer(("0.0.0.0", PORT), FailoverHandler)
    server.serve_forever()
