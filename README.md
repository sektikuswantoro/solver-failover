# solver-failover

Reverse proxy failover untuk solver CAPTCHA / tantangan Cloudflare yang kompatibel dengan API FlareSolverr (misalnya **Byparr**). Menerima `POST /v1` dari caller (Prowlarr via indexer proxy), meneruskan ke **solver primary**; jika primary gagal atau timeout, otomatis mencoba **solver secondary** dengan batas waktu sendiri dan satu retry untuk kesalahan TLS sementara.

Digunakan di media server (Armbian, `192.168.5.18`) sebagai container Docker di belakang Prowlarr.

## Fitur

- Failover otomatis primary → secondary saat primary tidak sukses
- Deteksi gagal: timeout, transport error, HTTP ≥ 500, `status: error`, atau `solution.cookies` kosong
- Batas waktu terpisah untuk backend primary dan fallback
- Satu retry transient TLS (`SSL_ERROR_BAD_CERT_DOMAIN`) dalam budget fallback yang tersisa
- Forwarding body JSON dan header (hop-by-hop dihapus) ke backend
- Health check: `GET /` dan `GET /health` mengembalikan `200 OK`
- Batas ukuran body (`MAX_BODY`, default 2 MiB)
- Dikemas sebagai image `python:3.11-alpine`, port `8192`

## Struktur repositori

```
solver-failover/
├── README.md
├── Dockerfile
├── server.py          # Reverse proxy failover (ThreadingHTTPServer + httpx)
├── compose.yaml       # Contoh Docker Compose
└── .env.example       # Contoh variabel lingkungan (salinan dari compose)
```

## Variabel lingkungan

| Variabel | Default server.py | Contoh compose.yaml | Keterangan |
|---|---|---|---|
| `PRIMARY_URL` | `http://192.168.5.12:8191/v1` | `http://192.168.5.12:8191/v1` | URL solver primary |
| `SECONDARY_URL` | `http://192.168.5.13:8191/v1` | `http://192.168.5.13:8191/v1` | URL solver cadangan |
| `PORT` | `8192` | `8192` | Port proxy |
| `BACKEND_TIMEOUT` | `80` detik | `50` detik | Batas waktu per attempt primary |
| `FALLBACK_TIMEOUT` | sama dengan `BACKEND_TIMEOUT` | `120` detik | Batas waktu attempt secondary (+ retry) |
| `RESPONSE_GRACE` | `5` detik | `5` detik | Cadangan respons (terjaga untuk kompatibilitas) |
| `MAX_BODY` | `2097152` (2 MiB) | — | Batas body request yang diterima |
| `LOG_LEVEL` | `INFO` | — | Tingkat log |

## Memulai

Prasyarat: Docker dan Docker Compose, jaringan Docker eksternal bernama `wahana-network` sudah ada.

```bash
# Clone repositori
git clone <url-repo-solver-failover>
cd solver-failover

# Salin contoh env dan sesuaikan URL solver
cp .env.example .env
# edit .env / compose.yaml jika URL solver berbeda

# Jalankan
docker compose up -d

# Lihat log
docker compose logs -f solver-failover
```

`compose.xml` menggunakan jaringan `external: wahana-network`. Pastikan jaringan tersebut dibuat terlebih dahulu di host:

```bash
docker network create wahana-network
```

## Menggunakan dengan Prowlarr

Tambahkan solver-failover sebagai solver/indexer proxy di Prowlarr sehingga request solver dilewatkan melalui proxy ini:

```
http://<host-solver-failover>:8192/v1
```

Prowlarr akan mengirim `POST /v1` dengan body JSON. solver-failover mencoba primary dulu; kalau gagal mencoba secondary, lalu mengembalikan respons backend apa adanya (termasuk `solution.cookies`) ke Prowlarr.

## Endpoint

- `GET /` — health check, `200` JSON dengan status dan URL primary/secondary
- `GET /health` — sama dengan `/`
- `POST /v1` — terima body JSON solver, forward ke backend dengan failover

Contoh respons health:

```json
{
  "status": "ok",
  "message": "Solver Failover Proxy Ready",
  "primary": "http://192.168.5.12:8191/v1",
  "secondary": "http://192.168.5.13:8191/v1"
}
```

Jika keduanya gagal, mengembalikan `504` dengan detail error primary dan secondary.

## Keputusan failover (ringkas)

1. Terima `POST /v1`, validasi body JSON dan ukuran.
2. Forward ke primary dengan `BACKEND_TIMEOUT`.
3. Jika primary sukses (`200`, `status: ok`, cookies tidak kosong) → kirim respons ke caller.
4. Jika primary gagal tetapi *retryable* (timeout, ≥500, solver error, cookies kosong) → coba secondary dengan `FALLBACK_TIMEOUT`.
5. Jika secondary gagal dengan `502` dan body mengandung `SSL_ERROR_BAD_CERT_DOMAIN` → coba sekali lagi dengan sisa waktu fallback.
6. Jika secondary masih gagal → `504` dengan keterangan error keduanya.

Validasi sertifikat TLS **tidak** dimatikan.

## Log

Log ditulis ke `stdout` dengan format:

```
%(asctime)s %(levelname)s %(message)s
```

Setiap request mencatat host target, timeout primary/secondary, hasil setiap backend (status, success, retryable, jumlah cookie, waktu berlalu), dan alasan failover.

## Catatan

- `PRIMARY_URL` / `SECONDARY_URL` default menunjuk ke solver di `192.168.5.12` dan `192.168.5.13`. Sesuaikan dengan lingkungan Anda.
- `maxTimeout` dalam body Prowlarr ditimpa oleh proxy menjadi batas waktu attempt yang sedang berjalan, sehingga Byparr tidak berhenti pada 60 detik sebelum budget wrapper habis.
- Jangan matikan validasi sertifikat TLS untuk mengatasi `SSL_ERROR_BAD_CERT_DOMAIN`; proxy sudah menangani retry-nya secara terbatas.

## Lisensi

MIT