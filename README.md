# ProbeOps

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)
![Kubernetes](https://img.shields.io/badge/Kubernetes-ready-326CE5?logo=kubernetes&logoColor=white)
![Helm](https://img.shields.io/badge/Helm-ready-0F1689?logo=helm&logoColor=white)
![Ansible](https://img.shields.io/badge/Ansible-ready-EE0000?logo=ansible&logoColor=white)
![Prometheus/Grafana](https://img.shields.io/badge/Observability-Prometheus%20%2F%20Grafana-E6522C?logo=prometheus&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub%20Actions-CI%2FCD-2088FF?logo=githubactions&logoColor=white)

ProbeOps is an end-to-end HTTP availability probing and operations platform. It combines a FastAPI API, a dedicated background worker, PostgreSQL, Redis Sentinel, Docker, Kubernetes, Helm, Ansible, Prometheus/Grafana, and an ELK log pipeline into one coherent delivery story.

## Tech Stack

- FastAPI application with a separate worker process
- PostgreSQL for durable target and check history storage
- Redis Sentinel for cached status and resilience experiments
- Docker for containerized packaging
- Kubernetes and Helm for environment-specific deployment
- Ansible for infrastructure provisioning and service automation
- Prometheus, Grafana, Elasticsearch, Logstash, Filebeat, and rsyslog for observability
- GitHub Actions and GHCR for build, ship, and rollout automation

## What This Project Demonstrates

- a clean split between API traffic and background execution
- PostgreSQL plus Redis Sentinel as a realistic production data layer
- container-first packaging with Docker
- Kubernetes and Helm deployment with `dev`, `qa`, and `prod` values
- GitHub Actions -> GHCR -> Helm -> rollout verification delivery flow
- Ansible-driven provisioning for application and infrastructure services
- Prometheus and Grafana for metrics, dashboards, and SLO/error-budget experiments
- ELK-based log shipping, indexing, and retention
- health probes, metrics endpoints, and operational readiness thinking

## Probe Semantics & Security

- **Availability criteria**: Only final HTTP `2xx` responses (`200 <= status_code < 300`) are marked healthy (`ok = true`). Redirects (`3xx`) are followed up to 5 hops with per-hop destination verification; client errors (`4xx`, such as `401`, `403`, `404`) and server errors (`5xx`) are marked unavailable (`ok = false`) with `error = "HTTP <code>"`.
- **Target management authentication**: `GET /targets`, `POST /targets`, `PATCH /targets/{id}`, and `DELETE /targets/{id}` require an API key (`X-API-Key: <key>` or `Authorization: Bearer <key>`) and fail closed (`503`) if `API_KEY` is not configured. Read-only operational endpoints (`/status*`, `/history*`, `/health`, `/metrics`) remain open for dashboards and scrapers.
- **SSRF protection**: Private, loopback, link-local, cloud metadata (`169.254.169.254`, `100.100.100.200`), and cluster-internal destinations are blocked on target creation, updates, and redirect hops unless `ALLOW_PRIVATE_TARGETS=true` is explicitly enabled.

## Kubernetes and Helm

The Helm chart lives in [`helm/uptime-monitor`](./helm/uptime-monitor) and supports environment-specific values files:

- [`values-dev.yaml`](./helm/uptime-monitor/values-dev.yaml)
- [`values-qa.yaml`](./helm/uptime-monitor/values-qa.yaml)
- [`values-prod.yaml`](./helm/uptime-monitor/values-prod.yaml)

Manual cluster deployment is provided in [`.github/workflows/kubernetes-deploy.yml`](./.github/workflows/kubernetes-deploy.yml) via `workflow_dispatch` on a `self-hosted` runner with cluster access:

- selects target namespace (`dev`, `qa`, or `prod`)
- builds the Docker image from the exact commit SHA and pushes it to GHCR
- configures `kubectl` and `Helm` using `KUBECONFIG_B64`
- lints the chart against the selected environment values
- injects runtime secrets (`DATABASE_URL`, `REDIS_SENTINEL_HOSTS`, `REDIS_PASSWORD`, `API_KEY`) from GitHub Secrets
- runs `helm upgrade --install --wait` (including the pre-install/pre-upgrade Alembic migration Job)
- verifies API and worker rollouts before exiting

## CI/CD

Continuous integration and cluster deployment are intentionally separated:

- **Automated CI on GitHub-hosted runners** ([`.github/workflows/ci.yml`](./.github/workflows/ci.yml)): triggers automatically on pushes to `main` and `fix/**`, pull requests to `main`, and manual runs — executing Ruff checks, `pytest` unit tests, Helm lint + template rendering for `dev`/`qa`/`prod`, `kubeconform` strict manifest schema validation, and Docker image build verification.
- **Controlled manual CD on self-hosted runners** ([`.github/workflows/kubernetes-deploy.yml`](./.github/workflows/kubernetes-deploy.yml), [`.github/workflows/ansible-deploy.yml`](./.github/workflows/ansible-deploy.yml)): triggered explicitly via `workflow_dispatch` when a target Kubernetes cluster or Ansible inventory and runtime GitHub Secrets are provisioned.

## Ansible

Ansible handles the infrastructure side of the story:

- provisioning of app, database, cache, exporter, and observability services
- Kubernetes bootstrap, control plane, worker, and addon roles
- repeatable systemd/service management
- environment-specific group variables and inventory

Useful entry points:

- [`ansible/playbooks/site.yml`](./ansible/playbooks/site.yml)
- [`ansible/playbooks/k8s-control-plane.yml`](./ansible/playbooks/k8s-control-plane.yml)
- [`ansible/playbooks/k8s-worker.yml`](./ansible/playbooks/k8s-worker.yml)
- [`ansible/playbooks/k8s-monitoring.yml`](./ansible/playbooks/k8s-monitoring.yml)

## Observability

This repository is built to be observable, not just runnable:

- Prometheus scrapes API, worker, node, PostgreSQL, and Redis metrics
- Grafana presents service health, latency, and error-budget views
- the log pipeline moves application and system logs through Filebeat and Logstash into Elasticsearch
- ELK retention is configured for a realistic operations lifecycle
- SLO and error-budget experiments are part of the dashboarding story

## Quick Start

```bash
git clone https://github.com/huyr527-rgb/probeops.git
cd probeops
docker compose up -d --build
```

Or run the API locally with `.env` configured (see `.env.example`):

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Then open (default Docker Compose host port is `18000`; local `uvicorn` uses `8000`):

- API docs: `http://127.0.0.1:18000/docs` (or `http://127.0.0.1:8000/docs` for local `uvicorn`)
- metrics: `http://127.0.0.1:18000/metrics` (worker metrics on `http://127.0.0.1:19101/metrics`)
- example API flows: [`docs/api-examples.md`](./docs/api-examples.md)

## Repository Layout

```text
app/           FastAPI app, worker, metrics, cache, and config
ansible/       provisioning, inventory, roles, and playbooks
helm/          Kubernetes Helm chart and environment values
k8s/           raw Kubernetes manifests and examples
infra/         Prometheus, logging, and service configuration
migrations/    database migrations
docs/          short supporting documentation
tests/         automated tests
```

## Why It Stands Out

This is not just an app repo. It is a compact, realistic operations showcase that ties together application code, runtime packaging, deployment automation, monitoring, logging, and rollout safety into one readable system.
