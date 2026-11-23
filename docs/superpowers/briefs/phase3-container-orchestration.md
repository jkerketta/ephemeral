# Phase 3: Container Orchestration - Implementation Brief

## Context
You are implementing Phase 3 of Ephemeral, a self-hosted PR sandbox orchestrator. Phase 1 established the foundation (FastAPI backend, Docker/Traefik setup, database models). Phase 2 added GitHub App integration (webhook verification, PR comments). Phase 3 is the core feature: building Docker images from PR branches, starting preview containers with Traefik routing, managing lifecycle, and posting preview URLs to PRs.

## Implementation Plan
Follow the detailed plan at: `docs/superpowers/plans/2026-08-18-phase3-container-orchestration.md`

The plan has 7 tasks:
1. Docker Image Builder - clone git repo, build image with correct tag
2. Container Lifecycle Manager - start container with Traefik labels, resource limits
3. Container Cleanup - stop/remove container and image
4. Database State Tracking - save preview state to database
5. Webhook Event Handler Integration - wire webhook events to orchestration
6. End-to-End Integration Test - full flow test
7. Documentation and Validation - README updates, testing guide

## Key Deliverables
1. **DockerService.build_image()** - clones git repo at specific commit, builds Docker image with tag `ephemeral/{repo}:pr-{pr_number}-{commit_sha[:8]}`
2. **DockerService.start_container()** - starts container with Traefik labels for routing, resource limits (512MB RAM, 50% CPU), returns container_id and preview_url
3. **DockerService.stop_container()** - stops and removes container, removes image
4. **DockerService.create_preview_record()** - saves preview state to database
5. **Webhook handler integration** - pull_request opened/synchronize/closed events trigger orchestration
6. **PR comment posting** - posts preview URL as PR comment with details
7. **Integration tests** - full webhook flow test
8. **Documentation** - README updates, testing guide

## Technical Requirements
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

## Tools & Skills
- **context7 MCP**: For Docker SDK docs, GitPython docs, Traefik docs
- **web-research**: If you need to look up specific implementation details
- **pytest**: For testing
- **pytest-cov**: For coverage reporting

## Acceptance Criteria
When done, all of these must work:
1. Docker image builds from git repo at specific commit
2. Container starts with Traefik labels and resource limits
3. Container stops and removes cleanly
4. Database records preview state
5. Webhook events trigger orchestration
6. PR comment posted with preview URL
7. All tests pass with >80% coverage
8. Documentation complete

## Progress Reporting
As you complete each task in the plan:
1. Mark the task as complete in the plan file
2. Commit your changes with descriptive messages
3. If you hit a blocker, document it clearly

## Out of Scope (Phase 4+)
- Test application (sample Next.js + Postgres app)
- Installer script
- Landing page
- Advanced features (log streaming, dashboard)

## Success Metrics
When you're done:
- All 7 tasks in the plan are marked complete
- All acceptance criteria pass
- Code is committed to the main branch
- Tests pass with good coverage
- PR is opened for review

## Questions?
If anything is unclear, refer to the plan file first. If still unclear, document your assumptions and proceed.

---

**Ready to build! 🚀**
