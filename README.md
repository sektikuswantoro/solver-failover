# solver-failover

Reverse proxy failover for FlareSolverr-compatible CAPTCHA/challenge solvers, including FlareSolverr and Byparr. Prowlarr sends `POST /v1`; this service tries one backend, then falls back to the other when the first fails. Successful backend preference is cached per target hostname (LRU, max 100 hosts) and resets on restart.

## Features

- Primary/secondary backend failover with adaptive per-host ordering.
- A `200` response with JSON `{"status":"ok"}` counts as success even when `solution.cookies` is empty. Empty cookies can be valid when no challenge needs solving.
- Backend timeouts are capped independently. Configure both to 90 seconds to fit within Prowlarr's 180-second maximum request timeout.
- Rebuilds outbound JSON and removes stale `Content-Length` so HTTPX computes the correct value.
- Removes hop-by-hop request headers before forwarding.
- `GET /` and `GET /health` health checks.
- Request body limit defaults to 2 MiB.

## Files

```text
solver-failover/
├── .github/workflows/docker.yml
├── Dockerfile
├── README.md
├── compose.yaml
├── server.py
└── test_adaptive_routing.py
```

## Configuration

`PRIMARY_URL`, `SECONDARY_URL`, and `PORT` are required environment variables. The Compose example uses port `8191`.

| Variable | Default | Description |
|---|---:|---|
| `PRIMARY_URL` | required | Primary solver endpoint |
| `SECONDARY_URL` | required | Fallback solver endpoint |
| `PORT` | required | Listen port |
| `BACKEND_TIMEOUT` | 90 seconds | Maximum primary attempt timeout |
| `FALLBACK_TIMEOUT` | `BACKEND_TIMEOUT` | Maximum secondary attempt timeout |
| `RESPONSE_GRACE` | 5 seconds | Grace added when deriving timeout from request `maxTimeout`, within configured backend cap |
| `MAX_BODY` | 2 MiB | Maximum accepted request body |
| `MAX_HOST_CACHE` | 100 | Maximum cached host preferences |
| `LOG_LEVEL` | `INFO` | Python logging level |

## Run with Docker Compose

Requires Docker Compose and an external Docker network named `wahana-network`.

```bash
docker network create wahana-network
docker compose up -d
docker compose logs -f solver-failover
```

Configure Prowlarr FlareSolverr proxy URL as:

```text
http://<solver-failover-host>:8191/v1
```

Set Prowlarr Request Timeout to at most `180` seconds. Keep `BACKEND_TIMEOUT` and `FALLBACK_TIMEOUT` at `90` seconds each for this deployment.

## API

- `GET /` or `GET /health`: returns health status and configured backend URLs.
- `POST /v1`: forwards FlareSolverr-compatible JSON to selected backend. Returns the backend response unchanged when successful.
- If both backends fail, returns HTTP `504` with backend error reasons.

## Tests

```bash
python3 -m unittest -v test_adaptive_routing.py
python3 -m py_compile server.py test_adaptive_routing.py
```

Tests cover default routing, host-isolated adaptive preference, preference reversal, bounded LRU eviction, timeout caps, rebuilt JSON without stale `Content-Length`, and successful responses with empty cookies.

## Build and publish

GitHub Actions builds GHCR images for `linux/amd64` and `linux/arm64` on pushes to `main` and version tags matching `v*`. Push to `main` updates `latest`; pushing a version tag publishes that tag.

```bash
docker pull ghcr.io/sektikuswantoro/solver-failover:latest
```

## License

MIT
