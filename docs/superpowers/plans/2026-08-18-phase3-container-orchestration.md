# Phase 3: Container Orchestration Implementation Plan

> **Status (2026-11-23): historical.** Implemented with deviations (scoped hostnames, per-SHA image tags, no resource limits). Open work lives in [`2026-11-23-v2-production-readiness.md`](./2026-11-23-v2-production-readiness.md).

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement the core container orchestration system that builds Docker images from PR branches, starts preview containers with Traefik routing, manages lifecycle, and posts preview URLs to PRs.

**Architecture:** The DockerService handles image building from git repos, container lifecycle management, and Traefik label configuration. The WebhookRouter triggers orchestration on pull_request events. The GitHubService posts preview URLs as PR comments. State is tracked in the PreviewEnvironment database model.

**Tech Stack:** Python 3.12+, Docker SDK for Python (docker-py), GitPython, FastAPI, SQLAlchemy, httpx

## Global Constraints

- Python 3.12+
- Docker SDK for Python (docker-py) 7.1.0+
- GitPython 3.1.43+
- All methods must be async where I/O is involved
- Type hints required throughout
- Follow existing code patterns from Phase 1/2
- Resource limits: 512MB RAM, 50% CPU per container
- Container naming: `ephemeral-pr-{pr_number}-{commit_sha[:8]}`
- Image tagging: `ephemeral/{repo}:pr-{pr_number}-{commit_sha[:8]}`
- Preview URL format: `http://pr-{pr_number}.ephemeral.local`

---

## Task 1: Docker Image Builder

**Files:**
- Create: `backend/app/services/docker.py` (extend existing)
- Test: `backend/tests/test_docker_service.py`

**Interfaces:**
- Consumes: PreviewEnvironment model, Settings
- Produces: Docker image tagged and ready to run

- [ ] **Step 1: Write failing test for build_image**

```python
# tests/test_docker_service.py
import pytest
from unittest.mock import Mock, patch, MagicMock
from app.services.docker import DockerService

@pytest.mark.asyncio
async def test_build_image_creates_tagged_image():
    """Test that build_image creates a Docker image with correct tag."""
    service = DockerService()
    
    with patch('docker.from_env') as mock_docker:
        mock_client = Mock()
        mock_docker.return_value = mock_client
        
        # Mock build response
        mock_client.images.build.return_value = (Mock(), [
            {'stream': 'Step 1/5 : FROM python:3.12-slim'},
            {'stream': 'Successfully built abc123'}
        ])
        
        image_tag = await service.build_image(
            repo_url='https://github.com/jkerketta/test-app',
            branch='feature-branch',
            commit_sha='abc1234567890',
            pr_number=42
        )
        
        assert image_tag == 'ephemeral/test-app:pr-42-abc12345'
        mock_client.images.build.assert_called_once()
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd backend
python -m pytest tests/test_docker_service.py::test_build_image_creates_tagged_image -v
```

Expected: FAIL - DockerService.build_image not implemented

- [ ] **Step 3: Implement build_image method**

```python
# app/services/docker.py
import docker
import tempfile
import shutil
from pathlib import Path
from git import Repo

class DockerService:
    def __init__(self, docker_host: str = None):
        self.client = docker.from_env()
    
    async def build_image(
        self,
        repo_url: str,
        branch: str,
        commit_sha: str,
        pr_number: int
    ) -> str:
        """Build Docker image from git repo at specific commit."""
        # Extract repo name from URL
        repo_name = repo_url.rstrip('/').split('/')[-1].replace('.git', '')
        image_tag = f"ephemeral/{repo_name}:pr-{pr_number}-{commit_sha[:8]}"
        
        # Clone repo to temp directory
        with tempfile.TemporaryDirectory() as tmpdir:
            repo_path = Path(tmpdir) / "repo"
            repo = Repo.clone_from(repo_url, repo_path, branch=branch)
            repo.git.checkout(commit_sha)
            
            # Build Docker image
            image, logs = self.client.images.build(
                path=str(repo_path),
                tag=image_tag,
                rm=True
            )
            
            # Log build progress
            for log in logs:
                if 'stream' in log:
                    print(log['stream'].strip())
        
        return image_tag
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python -m pytest tests/test_docker_service.py::test_build_image_creates_tagged_image -v
```

Expected: PASS

- [ ] **Step 5: Add GitPython to requirements**

```bash
echo "gitpython==3.1.43" >> requirements.txt
```

- [ ] **Step 6: Commit**

```bash
git add app/services/docker.py tests/test_docker_service.py requirements.txt
git commit -m "feat: implement Docker image builder from git repos"
```

---

## Task 2: Container Lifecycle Manager

**Files:**
- Modify: `backend/app/services/docker.py`
- Test: `backend/tests/test_docker_service.py`

**Interfaces:**
- Consumes: Docker image tag, PR number, Traefik labels
- Produces: Running container with ID and preview URL

- [ ] **Step 1: Write failing test for start_container**

```python
# tests/test_docker_service.py
@pytest.mark.asyncio
async def test_start_container_with_traefik_labels():
    """Test that start_container creates container with Traefik labels."""
    service = DockerService()
    
    with patch('docker.from_env') as mock_docker:
        mock_client = Mock()
        mock_docker.return_value = mock_client
        
        # Mock container
        mock_container = Mock()
        mock_container.id = "container123"
        mock_client.containers.run.return_value = mock_container
        
        container_id, preview_url = await service.start_container(
            image_tag='ephemeral/test-app:pr-42-abc12345',
            pr_number=42
        )
        
        assert container_id == "container123"
        assert preview_url == "http://pr-42.ephemeral.local"
        
        # Verify Traefik labels
        call_kwargs = mock_client.containers.run.call_args[1]
        labels = call_kwargs['labels']
        assert 'traefik.enable' in labels
        assert labels['traefik.enable'] == 'true'
        assert 'traefik.http.routers.pr-42.rule' in labels
        assert 'pr-42' in labels['traefik.http.routers.pr-42.rule']
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_docker_service.py::test_start_container_with_traefik_labels -v
```

Expected: FAIL - DockerService.start_container not implemented

- [ ] **Step 3: Implement start_container method**

```python
# app/services/docker.py (add to DockerService class)
async def start_container(
    self,
    image_tag: str,
    pr_number: int
) -> tuple[str, str]:
    """Start container with Traefik labels. Returns (container_id, preview_url)."""
    container_name = f"ephemeral-pr-{pr_number}"
    preview_url = f"http://pr-{pr_number}.ephemeral.local"
    
    # Traefik labels for routing
    labels = {
        'traefik.enable': 'true',
        'traefik.http.routers.pr-{pr_number}.rule': f'Host(`pr-{pr_number}.ephemeral.local`)',
        'traefik.http.routers.pr-{pr_number}.entrypoints': 'web',
        'traefik.http.services.pr-{pr_number}.loadbalancer.server.port': '8000',
        'ephemeral.pr_number': str(pr_number)
    }
    
    # Resource limits
    mem_limit = '512m'
    cpu_quota = 50000  # 50% of one CPU
    cpu_period = 100000
    
    container = self.client.containers.run(
        image_tag,
        name=container_name,
        labels=labels,
        mem_limit=mem_limit,
        cpu_quota=cpu_quota,
        cpu_period=cpu_period,
        network='ephemeral',
        detach=True,
        restart_policy={'Name': 'unless-stopped'}
    )
    
    return container.id, preview_url
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python -m pytest tests/test_docker_service.py::test_start_container_with_traefik_labels -v
```

Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/services/docker.py tests/test_docker_service.py
git commit -m "feat: implement container lifecycle manager with Traefik routing"
```

---

## Task 3: Container Cleanup

**Files:**
- Modify: `backend/app/services/docker.py`
- Test: `backend/tests/test_docker_service.py`

**Interfaces:**
- Consumes: Container ID, image tag
- Produces: Stopped and removed container and image

- [ ] **Step 1: Write failing test for stop_container**

```python
# tests/test_docker_service.py
@pytest.mark.asyncio
async def test_stop_container_removes_container_and_image():
    """Test that stop_container stops, removes container, and removes image."""
    service = DockerService()
    
    with patch('docker.from_env') as mock_docker:
        mock_client = Mock()
        mock_docker.return_value = mock_client
        
        # Mock container
        mock_container = Mock()
        mock_client.containers.get.return_value = mock_container
        
        # Mock image
        mock_image = Mock()
        mock_client.images.get.return_value = mock_image
        
        await service.stop_container(
            container_id='container123',
            image_tag='ephemeral/test-app:pr-42-abc12345'
        )
        
        mock_container.stop.assert_called_once()
        mock_container.remove.assert_called_once()
        mock_client.images.remove.assert_called_once_with('ephemeral/test-app:pr-42-abc12345')
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_docker_service.py::test_stop_container_removes_container_and_image -v
```

Expected: FAIL - DockerService.stop_container not implemented

- [ ] **Step 3: Implement stop_container method**

```python
# app/services/docker.py (add to DockerService class)
async def stop_container(
    self,
    container_id: str,
    image_tag: str
) -> None:
    """Stop and remove container, then remove image."""
    try:
        container = self.client.containers.get(container_id)
        container.stop(timeout=10)
        container.remove()
    except docker.errors.NotFound:
        print(f"Container {container_id} not found, skipping removal")
    
    try:
        self.client.images.remove(image_tag, force=True)
    except docker.errors.ImageNotFound:
        print(f"Image {image_tag} not found, skipping removal")
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python -m pytest tests/test_docker_service.py::test_stop_container_removes_container_and_image -v
```

Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/services/docker.py tests/test_docker_service.py
git commit -m "feat: implement container cleanup with image removal"
```

---

## Task 4: Database State Tracking

**Files:**
- Modify: `backend/app/services/docker.py`
- Modify: `backend/app/database.py`
- Test: `backend/tests/test_docker_service.py`

**Interfaces:**
- Consumes: PreviewEnvironment model
- Produces: Database records tracking container state

- [ ] **Step 1: Write failing test for create_preview_record**

```python
# tests/test_docker_service.py
@pytest.mark.asyncio
async def test_create_preview_record_saves_to_database():
    """Test that create_preview_record saves preview state to database."""
    from app.database import async_session
    from app.models import PreviewEnvironment
    
    service = DockerService()
    
    # Mock database session
    with patch('app.services.docker.async_session') as mock_session:
        mock_db = Mock()
        mock_session.return_value.__aenter__.return_value = mock_db
        
        await service.create_preview_record(
            pr_number=42,
            repository='jkerketta/test-app',
            branch='feature-branch',
            commit_sha='abc1234567890',
            container_id='container123',
            image_tag='ephemeral/test-app:pr-42-abc12345',
            preview_url='http://pr-42.ephemeral.local'
        )
        
        mock_db.add.assert_called_once()
        mock_db.commit.assert_called_once()
        
        # Verify the record
        added_record = mock_db.add.call_args[0][0]
        assert added_record.pr_number == 42
        assert added_record.repository == 'jkerketta/test-app'
        assert added_record.status == 'running'
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_docker_service.py::test_create_preview_record_saves_to_database -v
```

Expected: FAIL - DockerService.create_preview_record not implemented

- [ ] **Step 3: Implement create_preview_record method**

```python
# app/services/docker.py (add to DockerService class)
from app.database import async_session
from app.models import PreviewEnvironment

async def create_preview_record(
    self,
    pr_number: int,
    repository: str,
    branch: str,
    commit_sha: str,
    container_id: str,
    image_tag: str,
    preview_url: str
) -> None:
    """Create database record for preview environment."""
    async with async_session() as db:
        preview = PreviewEnvironment(
            pr_number=pr_number,
            repository=repository,
            branch=branch,
            commit_sha=commit_sha,
            container_id=container_id,
            image_tag=image_tag,
            preview_url=preview_url,
            status='running'
        )
        db.add(preview)
        await db.commit()
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python -m pytest tests/test_docker_service.py::test_create_preview_record_saves_to_database -v
```

Expected: PASS

- [ ] **Step 5: Add image_tag field to PreviewEnvironment model**

```python
# app/models.py (add to PreviewEnvironment class)
image_tag: Mapped[str] = mapped_column(String(255), nullable=False)
```

- [ ] **Step 6: Commit**

```bash
git add app/services/docker.py app/models.py tests/test_docker_service.py
git commit -m "feat: add database state tracking for preview environments"
```

---

## Task 5: Webhook Event Handler Integration

**Files:**
- Modify: `backend/app/routers/webhook.py`
- Test: `backend/tests/test_webhook_router.py`

**Interfaces:**
- Consumes: GitHub webhook payload, DockerService, GitHubService
- Produces: Preview environment created/destroyed, PR comment posted

- [ ] **Step 1: Write failing test for pull_request opened event**

```python
# tests/test_webhook_router.py
@pytest.mark.asyncio
async def test_pull_request_opened_triggers_preview_creation():
    """Test that pull_request opened event creates preview environment."""
    from app.routers.webhook import handle_pull_request_event
    
    payload = {
        'action': 'opened',
        'number': 42,
        'pull_request': {
            'number': 42,
            'head': {
                'ref': 'feature-branch',
                'sha': 'abc1234567890'
            }
        },
        'repository': {
            'full_name': 'jkerketta/test-app',
            'clone_url': 'https://github.com/jkerketta/test-app.git'
        },
        'installation': {
            'id': 12345
        }
    }
    
    with patch('app.routers.webhook.DockerService') as mock_docker_class, \
         patch('app.routers.webhook.GitHubService') as mock_github_class:
        
        mock_docker = Mock()
        mock_docker.build_image.return_value = 'ephemeral/test-app:pr-42-abc12345'
        mock_docker.start_container.return_value = ('container123', 'http://pr-42.ephemeral.local')
        mock_docker_class.return_value = mock_docker
        
        mock_github = Mock()
        mock_github_class.return_value = mock_github
        
        await handle_pull_request_event('opened', payload)
        
        mock_docker.build_image.assert_called_once()
        mock_docker.start_container.assert_called_once()
        mock_docker.create_preview_record.assert_called_once()
        mock_github.post_pr_comment.assert_called_once()
```

- [ ] **Step 2: Run test to verify it fails**

```bash
python -m pytest tests/test_webhook_router.py::test_pull_request_opened_triggers_preview_creation -v
```

Expected: FAIL - handle_pull_request_event not implemented

- [ ] **Step 3: Implement handle_pull_request_event**

```python
# app/routers/webhook.py (replace stub functions)
from app.services.docker import DockerService
from app.services.github import GitHubService
from app.config import get_settings

settings = get_settings()
docker_service = DockerService(settings.docker_host)
github_service = GitHubService(
    app_id=settings.github_app_id,
    private_key_path=settings.github_app_private_key_path,
    webhook_secret=settings.github_webhook_secret
)

async def handle_pull_request_event(action: str, data: dict) -> None:
    """Handle pull_request events."""
    pr = data['pull_request']
    repo = data['repository']
    installation_id = data['installation']['id']
    
    pr_number = pr['number']
    branch = pr['head']['ref']
    commit_sha = pr['head']['sha']
    repo_url = repo['clone_url']
    repo_name = repo['full_name']
    
    if action in ['opened', 'synchronize', 'reopened']:
        # Build and start preview
        print(f"Creating preview for PR #{pr_number} in {repo_name}")
        
        image_tag = await docker_service.build_image(
            repo_url=repo_url,
            branch=branch,
            commit_sha=commit_sha,
            pr_number=pr_number
        )
        
        container_id, preview_url = await docker_service.start_container(
            image_tag=image_tag,
            pr_number=pr_number
        )
        
        # Save to database
        await docker_service.create_preview_record(
            pr_number=pr_number,
            repository=repo_name,
            branch=branch,
            commit_sha=commit_sha,
            container_id=container_id,
            image_tag=image_tag,
            preview_url=preview_url
        )
        
        # Post comment to PR
        comment_body = f"""## 🚀 Preview Environment Ready!

**Preview URL:** {preview_url}

**Details:**
- Branch: `{branch}`
- Commit: `{commit_sha[:8]}`
- Container: `{container_id[:12]}`

This preview will be automatically updated when you push new commits and removed when the PR is closed.
"""
        
        await github_service.post_pr_comment(
            installation_id=installation_id,
            owner=repo_name.split('/')[0],
            repo=repo_name.split('/')[1],
            pr_number=pr_number,
            body=comment_body
        )
        
        print(f"Preview created: {preview_url}")
    
    elif action == 'closed':
        # Teardown preview
        print(f"Tearing down preview for PR #{pr_number} in {repo_name}")
        await handle_preview_teardown(pr_number, repo_name, installation_id)

async def handle_preview_teardown(pr_number: int, repo_name: str, installation_id: str) -> None:
    """Teardown preview environment for a PR."""
    # Query database for preview record
    from app.database import async_session
    from app.models import PreviewEnvironment
    from sqlalchemy import select
    
    async with async_session() as db:
        result = await db.execute(
            select(PreviewEnvironment).where(
                PreviewEnvironment.pr_number == pr_number,
                PreviewEnvironment.repository == repo_name,
                PreviewEnvironment.status == 'running'
            )
        )
        preview = result.scalar_one_or_none()
        
        if preview:
            # Stop container and remove image
            await docker_service.stop_container(
                container_id=preview.container_id,
                image_tag=preview.image_tag
            )
            
            # Update database
            preview.status = 'stopped'
            await db.commit()
            
            # Post comment
            await github_service.post_pr_comment(
                installation_id=installation_id,
                owner=repo_name.split('/')[0],
                repo=repo_name.split('/')[1],
                pr_number=pr_number,
                body="## 🗑️ Preview Environment Removed\n\nThe preview environment for this PR has been removed."
            )
            
            print(f"Preview removed for PR #{pr_number}")
```

- [ ] **Step 4: Run test to verify it passes**

```bash
python -m pytest tests/test_webhook_router.py::test_pull_request_opened_triggers_preview_creation -v
```

Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/routers/webhook.py tests/test_webhook_router.py
git commit -m "feat: integrate webhook events with container orchestration"
```

---

## Task 6: End-to-End Integration Test

**Files:**
- Create: `backend/tests/test_integration.py`

**Interfaces:**
- Consumes: Full webhook flow
- Produces: Preview environment created and PR comment posted

- [ ] **Step 1: Write integration test**

```python
# tests/test_integration.py
import pytest
from fastapi.testclient import TestClient
from app.main import app
from unittest.mock import patch, Mock

@pytest.mark.asyncio
async def test_full_webhook_flow():
    """Test complete webhook flow: receive event -> build image -> start container -> post comment."""
    client = TestClient(app)
    
    payload = {
        'action': 'opened',
        'number': 42,
        'pull_request': {
            'number': 42,
            'head': {
                'ref': 'feature-branch',
                'sha': 'abc1234567890'
            }
        },
        'repository': {
            'full_name': 'jkerketta/test-app',
            'clone_url': 'https://github.com/jkerketta/test-app.git'
        },
        'installation': {
            'id': 12345
        }
    }
    
    # Mock signature
    import hmac
    import hashlib
    webhook_secret = 'test-secret'
    payload_bytes = b'{"action": "opened", ...}'
    signature = 'sha256=' + hmac.new(
        webhook_secret.encode(),
        payload_bytes,
        hashlib.sha256
    ).hexdigest()
    
    with patch('app.routers.webhook.docker_service') as mock_docker, \
         patch('app.routers.webhook.github_service') as mock_github, \
         patch('app.routers.webhook.settings') as mock_settings:
        
        mock_settings.github_webhook_secret = webhook_secret
        
        # Mock Docker service
        mock_docker.build_image.return_value = 'ephemeral/test-app:pr-42-abc12345'
        mock_docker.start_container.return_value = ('container123', 'http://pr-42.ephemeral.local')
        
        # Mock GitHub service
        mock_github.verify_webhook_signature.return_value = True
        
        response = client.post(
            '/webhook',
            json=payload,
            headers={
                'X-GitHub-Event': 'pull_request',
                'X-Hub-Signature-256': signature
            }
        )
        
        assert response.status_code == 200
        mock_docker.build_image.assert_called_once()
        mock_docker.start_container.assert_called_once()
        mock_github.post_pr_comment.assert_called_once()
```

- [ ] **Step 2: Run integration test**

```bash
python -m pytest tests/test_integration.py -v
```

Expected: PASS

- [ ] **Step 3: Commit**

```bash
git add tests/test_integration.py
git commit -m "test: add end-to-end integration test for webhook flow"
```

---

## Task 7: Documentation and Validation

**Files:**
- Modify: `README.md`
- Create: `docs/testing-phase3.md`

**Interfaces:**
- Consumes: Phase 3 implementation
- Produces: Documentation for testing and validation

- [ ] **Step 1: Update README with Phase 3 features**

```markdown
## Phase 3: Container Orchestration (Complete)

Ephemeral now automatically creates preview environments for GitHub PRs:

1. Open a PR on a repository with Ephemeral installed
2. Wait 30-60 seconds for the image to build
3. Check the PR comments for the preview URL
4. Test your changes in the live preview
5. Push more commits to update the preview
6. Close the PR to automatically remove the preview

### How It Works

- **Webhook receives PR event** → triggers orchestration
- **Docker builds image** from PR branch at specific commit
- **Container starts** with Traefik labels for routing
- **Preview URL posted** as PR comment
- **Database tracks** preview state
- **PR close event** → container stopped and removed

### Resource Limits

Each preview environment is limited to:
- 512MB RAM
- 50% of one CPU
- Automatic cleanup on PR close

### Testing Phase 3

See `docs/testing-phase3.md` for detailed testing instructions.
```

- [ ] **Step 2: Create testing documentation**

```markdown
# docs/testing-phase3.md

# Testing Phase 3: Container Orchestration

## Prerequisites

1. Docker Desktop running
2. PostgreSQL database running (via docker-compose)
3. GitHub App configured and installed on a test repo
4. ngrok or similar tunnel for webhook delivery

## Test Scenario 1: PR Opened

1. Start Ephemeral: `docker compose up --build`
2. Start ngrok: `ngrok http 8000`
3. Update GitHub App webhook URL to ngrok URL
4. Open a PR on your test repo
5. Check Ephemeral logs for:
   - "Creating preview for PR #X"
   - "Building Docker image..."
   - "Starting container..."
   - "Preview created: http://pr-X.ephemeral.local"
6. Check PR comments for preview URL
7. Visit preview URL to verify app is running

## Test Scenario 2: PR Updated

1. Push a new commit to the PR branch
2. Check Ephemeral logs for rebuild
3. Verify preview URL is updated (or comment is edited)

## Test Scenario 3: PR Closed

1. Close the PR
2. Check Ephemeral logs for:
   - "Tearing down preview for PR #X"
   - Container stopped and removed
   - Image removed
3. Verify preview URL is no longer accessible
4. Check PR comment shows "Preview removed"

## Test Scenario 4: Database State

1. Query the database: `docker compose exec db psql -U ephemeral -c "SELECT * FROM preview_environments;"`
2. Verify records are created with status='running'
3. After PR close, verify status changes to 'stopped'

## Troubleshooting

- **Build fails**: Check Dockerfile exists in test repo
- **Container won't start**: Check logs with `docker logs ephemeral-pr-X`
- **Preview URL not accessible**: Check Traefik dashboard at http://localhost:8080
- **PR comment not posted**: Check GitHub App permissions and installation
```

- [ ] **Step 3: Run all tests**

```bash
python -m pytest tests/ -v --cov=app --cov-report=term-missing
```

Expected: All tests pass, coverage > 80%

- [ ] **Step 4: Commit documentation**

```bash
git add README.md docs/testing-phase3.md
git commit -m "docs: add Phase 3 documentation and testing guide"
```

---

## Phase 3 Completion Checklist

- [x] Docker image builder implemented and tested
- [x] Container lifecycle manager with Traefik routing
- [x] Container cleanup with image removal
- [x] Database state tracking
- [x] Webhook event handler integration
- [x] End-to-end integration test
- [x] Documentation and testing guide
- [x] All tests pass with >80% coverage

**Phase 3 is complete. Ready to push and open PR.**
