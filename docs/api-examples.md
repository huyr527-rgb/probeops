# API Examples

This file keeps the README short while preserving the most useful request patterns for local exploration.

> **Note:** Target management endpoints (`/targets*`) require `X-API-Key` (or `Authorization: Bearer <key>`). In `.env.example` and `docker-compose.yml`, the default development key is `probeops-dev-key`. Docker Compose maps the API to host port `18000` by default (`http://127.0.0.1:18000`); adjust to `8000` if running `uvicorn` directly.

## Health Check

```bash
curl http://127.0.0.1:18000/health
```

## Create a Target

```bash
curl -X POST http://127.0.0.1:18000/targets \
  -H "Content-Type: application/json" \
  -H "X-API-Key: probeops-dev-key" \
  -d '{
    "name": "Example",
    "url": "https://example.com",
    "interval_sec": 30,
    "timeout_ms": 3000,
    "enabled": true
  }'
```

## List Targets

```bash
curl http://127.0.0.1:18000/targets \
  -H "X-API-Key: probeops-dev-key"
```

## Read Status (Public Read-Only)

```bash
curl http://127.0.0.1:18000/status
curl http://127.0.0.1:18000/status/1
```

## Read History (Public Read-Only)

```bash
curl http://127.0.0.1:18000/history/1
curl "http://127.0.0.1:18000/history/1?limit=10"
```

## Update a Target

```bash
curl -X PATCH http://127.0.0.1:18000/targets/1 \
  -H "Content-Type: application/json" \
  -H "X-API-Key: probeops-dev-key" \
  -d '{"enabled": false}'
```

## Delete a Target

```bash
curl -X DELETE http://127.0.0.1:18000/targets/1 \
  -H "X-API-Key: probeops-dev-key"
```
