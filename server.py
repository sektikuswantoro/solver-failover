import json
import logging
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import httpx

PRIMARY_URL = os.getenv("PRIMARY_URL", "http://192.168.5.12:8191/v1")
SECONDARY_URL = os.getenv("SECONDARY_URL", "http://192.168.5.13:8191/v1")
PORT = int(os.getenv("PORT", "8192"))
BACKEND_TIMEOUT = float(os.getenv("BACKEND_TIMEOUT", "80"))
FALLBACK_TIMEOUT = float(os.getenv("FALLBACK_TIMEOUT", str(BACKEND_TIMEOUT)))
RESPONSE_GRACE = float(os.getenv("RESPONSE_GRACE", "5"))
MAX_BODY = int(os.getenv("MAX_BODY", str(2 * 1024 * 1024)))

HOP_BY_HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length",
}

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("solver-failover")


def timeout_for(payload, configured):
    """Use wrapper's bounded backend budget; caller maxTimeout may be too low.

    Prowlarr can send maxTimeout=60000 even when its proxy request timeout is
    larger. Byparr may need more than 60 seconds to clear a challenge, so the
    wrapper owns the per-backend budget and keeps the two attempts within the
    configured Prowlarr request timeout.
    """
    return configured


def target_host(payload):
    try:
        return urlsplit(str(payload.get("url", ""))).netloc or "unknown"
    except Exception:
        return "unknown"


class FailoverHandler(BaseHTTPRequestHandler):
    server_version = "SolverFailover/3"

    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path not in ("/", "/health"):
            self.send_json(404, {"status": "error", "message": "Not found"})
            return
        self.send_json(200, {
            "status": "ok",
            "message": "Solver Failover Proxy Ready",
            "primary": PRIMARY_URL,
            "secondary": SECONDARY_URL,
        })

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
            if key.lower() not in HOP_BY_HOP_HEADERS
        }
        forwarded_headers["Content-Type"] = "application/json"
        host = target_host(payload)
        primary_timeout = timeout_for(payload, BACKEND_TIMEOUT)
        secondary_timeout = timeout_for(payload, FALLBACK_TIMEOUT)
        log.info(
            "request host=%s primary_timeout=%.1fs secondary_timeout=%.1fs",
            host, primary_timeout, secondary_timeout,
        )

        primary = self.forward_request(
            "primary", PRIMARY_URL, body, forwarded_headers, primary_timeout
        )
        if primary["success"]:
            self.send_backend_response(primary)
            return
        if not primary["retryable"]:
            self.send_backend_response(primary)
            return

        log.warning(
            "primary failed host=%s status=%s reason=%s; trying secondary",
            host, primary["status"], primary["reason"],
        )
        fallback_started = time.monotonic()
        secondary = self.forward_request(
            "secondary", SECONDARY_URL, body, forwarded_headers, secondary_timeout
        )

        # Byparr can intermittently fail its browser navigation with a
        # certificate-domain error even though the container's curl path has
        # valid DNS/TLS. Retry once within the same bounded fallback budget.
        # Do not disable certificate validation.
        secondary_body = secondary.get("content", b"")
        transient_tls = (
            secondary.get("status") == 502
            and b"SSL_ERROR_BAD_CERT_DOMAIN" in secondary_body
        )
        if transient_tls:
            elapsed = time.monotonic() - fallback_started
            remaining = secondary_timeout - elapsed
            if remaining >= 10:
                log.warning(
                    "secondary transient TLS failure host=%s; retrying with %.1fs remaining",
                    host, remaining,
                )
                secondary = self.forward_request(
                    "secondary-retry", SECONDARY_URL, body,
                    forwarded_headers, remaining
                )

        if secondary["status"] is not None:
            self.send_backend_response(secondary)
            return

        self.send_json(504, {
            "status": "error",
            "message": "Both solver backends timed out or failed",
            "primary_error": primary["reason"],
            "secondary_error": secondary["reason"],
        })

    def forward_request(self, name, target_url, body, headers, timeout_seconds):
        started = time.monotonic()
        try:
            timeout = httpx.Timeout(
                timeout_seconds,
                connect=min(10.0, timeout_seconds),
                write=min(10.0, timeout_seconds),
                pool=min(10.0, timeout_seconds),
            )
            # Prowlarr commonly sends maxTimeout=60000 even when its proxy
            # request budget is larger. Raise backend maxTimeout to this
            # attempt's bounded budget, otherwise Byparr stops at 60 seconds
            # before the wrapper's timeout can help.
            request_body = body
            try:
                backend_payload = json.loads(body)
                if isinstance(backend_payload, dict):
                    backend_payload = dict(backend_payload)
                    backend_payload["maxTimeout"] = max(1000, int(timeout_seconds * 1000))
                    request_body = json.dumps(
                        backend_payload, separators=(",", ":")
                    ).encode()
            except (TypeError, ValueError):
                pass
            with httpx.Client(timeout=timeout, follow_redirects=False) as client:
                response = client.post(target_url, content=request_body, headers=headers)
            elapsed = time.monotonic() - started
            content = response.content
            try:
                data = response.json()
            except ValueError:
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
                "%s result status=%s success=%s retryable=%s cookies=%s elapsed=%.1fs",
                name, response.status_code, success, retryable, cookie_count, elapsed,
            )
            return {
                "status": response.status_code,
                "content": content,
                "content_type": response.headers.get("content-type", "application/json"),
                "success": success,
                "retryable": retryable,
                "reason": reason,
            }
        except httpx.TimeoutException as exc:
            elapsed = time.monotonic() - started
            reason = f"timeout: {type(exc).__name__}"
            log.warning("%s result timeout elapsed=%.1fs", name, elapsed)
            return {
                "status": None, "content": b"", "content_type": "application/json",
                "success": False, "retryable": True, "reason": reason,
            }
        except httpx.HTTPError as exc:
            elapsed = time.monotonic() - started
            reason = f"transport: {type(exc).__name__}"
            log.warning("%s result transport_error=%s elapsed=%.1fs", name, type(exc).__name__, elapsed)
            return {
                "status": None, "content": b"", "content_type": "application/json",
                "success": False, "retryable": True, "reason": reason,
            }
        except Exception as exc:
            elapsed = time.monotonic() - started
            reason = f"unexpected: {type(exc).__name__}"
            log.exception("%s result unexpected_error elapsed=%.1fs", name, elapsed)
            return {
                "status": None, "content": b"", "content_type": "application/json",
                "success": False, "retryable": True, "reason": reason,
            }

    def send_backend_response(self, result):
        status = result["status"] or 502
        content = result["content"] or json.dumps(
            {"status": "error", "message": result["reason"]}
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", result["content_type"])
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
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        try:
            self.wfile.write(content)
        except BrokenPipeError:
            log.warning("client disconnected before JSON response was written")

    def log_message(self, format_string, *args):
        log.info("client=%s %s", self.client_address[0], format_string % args)


class ThreadedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    log.info(
        "starting port=%s primary=%s secondary=%s backend_timeout=%.1fs fallback_timeout=%.1fs response_grace=%.1fs",
        PORT, PRIMARY_URL, SECONDARY_URL, BACKEND_TIMEOUT, FALLBACK_TIMEOUT, RESPONSE_GRACE,
    )
    server = ThreadedHTTPServer(("0.0.0.0", PORT), FailoverHandler)
    server.serve_forever()
