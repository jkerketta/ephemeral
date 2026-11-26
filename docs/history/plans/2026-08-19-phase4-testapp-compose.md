# Phase 4: Test Application + Docker Compose Support — Implementation Plan

> **Status (2026-11-23): historical.** Tasks 1–6 shipped (recreate-on-attach design, live E2E 2026-09-16); the "limits on ALL stack containers" constraint was never implemented. V2 replaces the recreate with an override file — see [`2026-11-23-v2-production-readiness.md`](./2026-11-23-v2-production-readiness.md).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prove the full Ephemeral loop end-to-end by adding minimal Docker Compose support to Ephemeral and building a sample Next.js + Postgres test app that exercises it via a real PR.

**Architecture:** Ephemeral detects a `docker-compose.yml` in a PR branch and, when present, builds/starts the whole stack through the `docker compose` CLI (offloaded off the event loop) under project name `ephemeral-pr-{n}`; Traefik routing labels are injected post-start onto the service marked `ephemeral.web=true`. Repos without a compose file keep the existing single-Dockerfile flow. The test app is a separate repo (`jkerketta/ephemeral-test-app`) containing Next.js 14 + Prisma + Postgres with its own `docker-compose.yml`.

**Tech Stack:** Python 3.12+, docker compose CLI v2, Next.js 14 (App Router), Prisma, PostgreSQL 16

## Global Constraints

- Python 3.12+; all I/O async or offloaded via `run_in_executor`
- Compose invoked as subprocess (`docker compose -p ephemeral-pr-{n} ...`) — never block the loop
- Teardown MUST run `docker compose down -v` for compose stacks so volumes do not leak
- Traefik labels injected onto the container bearing label `ephemeral.web=true`; router/service names namespaced per PR (`preview-{pr_number}`, per Fix 1 of Phase 3)
- Resource limits applied to ALL stack containers (512MB / 50% CPU each)
- Test app must build from cold cache in <5 minutes
- All secrets via `.env` only; test app uses throwaway credentials
- Type hints throughout; follow existing patterns from Phases 1-3

---

## Task 1: Compose Detection in create_preview

**Files:**
- Modify: `backend/app/services/github.py`
- Modify: `backend/app/services/docker.py`
- Test: `backend/tests/test_compose_support.py`

**Interfaces:**
- Produces: `DockerService.has_compose(repo_path: Path) -> bool`, `DockerService.compose_up(project: str, repo_path: Path) -> list[str]` (returns container IDs)

- [ ] **Step 1: Write failing test for compose detection**

```python
def test_has_compose_true_when_file_present(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("services: {}")
    assert DockerService().has_compose(tmp_path) is True

def test_has_compose_false_when_absent(tmp_path):
    assert DockerService().has_compose(tmp_path) is False
```

- [ ] **Step 2: Run test to verify it fails** — `pytest tests/test_compose_support.py -v` → FAIL

- [ ] **Step 3: Implement has_compose**

```python
def has_compose(self, repo_path: Path) -> bool:
    return (repo_path / "docker-compose.yml").is_file()
```

- [ ] **Step 4: Write failing test for compose_up** — mock `subprocess.run`; assert command is `docker compose -p ephemeral-pr-42 up -d --build` run with cwd=repo_path; assert returned container IDs come from `docker compose -p ephemeral-pr-42 ps -q`.

- [ ] **Step 5: Implement compose_up** (sync method; callers wrap in executor)

```python
def compose_up(self, project: str, repo_path: Path) -> list[str]:
    import subprocess
    subprocess.run(
        ["docker", "compose", "-p", project, "up", "-d", "--build"],
        cwd=repo_path, check=True, capture_output=True, timeout=600,
    )
    out = subprocess.run(
        ["docker", "compose", "-p", project, "ps", "-q"],
        cwd=repo_path, check=True, capture_output=True, timeout=60,
    )
    return out.stdout.decode().split()
```

- [ ] **Step 6: Tests pass → commit** `"feat: add docker compose detection and stack bring-up"`

---

## Task 2: Traefik Label Injection for Stacks

**Files:**
- Modify: `backend/app/services/docker.py`
- Test: `backend/tests/test_compose_support.py`

**Interfaces:**
- Produces: `DockerService.attach_traefik(container_id: str, pr_number: int) -> None`

- [ ] **Step 1: Failing test** — mock Docker client; find container with label `ephemeral.web=true` among stack containers; assert labels set use `preview-{pr_number}` namespace and default port from settings.

- [ ] **Step 2: Implement attach_traefik**

```python
def attach_traefik(self, container_ids: list[str], pr_number: int) -> str:
    web = next((cid for cid in container_ids
                if self._get_client().containers.get(cid).labels.get("ephemeral.web") == "true"), None)
    if web is None:
        raise ContainerError("no container labeled ephemeral.web=true in stack")
    c = self._get_client().containers.get(web)
    domain = self.settings.traefik_domain
    port = str(self.settings.default_port)
    # docker cannot add labels post-create; recreate is required.
    ...
```

NOTE (design): Docker does not support adding labels after creation. Two options:
(a) require users to put Traefik labels in their compose file using env placeholders `pr-${PR_NUMBER:-0}` and document `EPHEMERAL_PR_NUMBER` passthrough;
(b) recreate the web container with added labels.
**Chosen: (b)** — stop+remove web container, then `containers.run` same image with identical config + Traefik labels joined to the `ephemeral` network. Keeps user compose files clean. Implement accordingly with tests mocking the recreate path.

- [ ] **Step 3: Tests pass → commit** `"feat: inject per-PR Traefik routing onto compose stacks"`

---

## Task 3: Wire Compose Path into Webhook Lifecycle

**Files:**
- Modify: `backend/app/services/github.py` (`create_preview`, teardown)
- Test: `backend/tests/test_github_service.py`

- [ ] **Step 1: Failing test** — given cloned repo contains compose file, `create_preview` calls `has_compose`→`compose_up`→`attach_traefik` (all via executor), records preview_url, and stores `stack=True` on the DB record; given no compose file, existing single-image flow runs unchanged.

- [ ] **Step 2: Add `stack: Mapped[bool] = mapped_column(default=False)`** to `PreviewEnvironment`.

- [ ] **Step 3: Implement branch** in `create_preview` inside the existing lock:

```python
if await loop.run_in_executor(None, lambda: docker_service.has_compose(clone_dir)):
    ids = await loop.run_in_executor(None, docker_service.compose_up, f"ephemeral-pr-{n}", clone_dir)
    preview_url = await loop.run_in_executor(None, docker_service.attach_traefik, ids, n)
    stack = True
else:
    ...existing single-image path...
```

Teardown: if `record.stack`, run `docker compose -p ephemeral-pr-{n} down -v` (executor); else existing stop/remove path.

- [ ] **Step 4: Tests pass → commit** `"feat: route webhook lifecycle through compose stacks when present"`

---

## Task 4: The Test App (`jkerketta/ephemeral-test-app`)

**Files:** new private repo, scaffolded locally under `projects/ephemeral-test-app`

- [ ] **Step 1:** Create the repo via the GitHub CLI (private), push scaffold: Next.js 14 App Router + TypeScript + Prisma + PostgreSQL 16; one Todo model; `/` page lists/adds todos; health endpoint `/api/health`.
- [ ] **Step 2:** `Dockerfile` (multi-stage node:20-slim, standalone output) + `docker-compose.yml` with services `web` (label `ephemeral.web=true`) and `db` (postgres:16-alpine, tmpfs data).
- [ ] **Step 3:** Local smoke: `docker compose up` serves app at :3000 with working todo CRUD against Postgres.
- [ ] **Step 4:** Commit + push main.

---

## Task 5: End-to-End Validation

- [ ] Open a PR on `ephemeral-test-app` → confirm Ephemeral logs compose build/up, PR comment posts preview URL, URL serves the live app with DB-backed todos.
- [ ] Push second commit → stack rebuilds, same PR updated.
- [ ] Close PR → `compose down -v` runs, no leftover containers/volumes (`docker ps -a`, `docker volume ls` filtered by `ephemeral-pr-42` empty).

## Task 6: Docs

- Update README: "Compose apps supported — mark your web service with `ephemeral.web=true`"; testing guide section for the compose flow.

**Phase 4 complete when Tasks 1-6 pass.**
