# Phase 1 Implementation Brief

## Mission
Implement the core infrastructure for Ephemeral - a self-hosted PR sandbox orchestrator.

## Plan Reference
Follow the detailed implementation plan at:
`docs/superpowers/plans/2026-08-18-phase1-core-infrastructure.md`

## What You're Building
Ephemeral automatically spins up preview environments for GitHub PRs. Phase 1 establishes the foundation:
- Project structure with backend, frontend, installer, and docs directories
- Docker Compose setup with Traefik reverse proxy
- FastAPI backend with health check and webhook endpoints
- Database models for tracking preview environments
- Service stubs for GitHub and Docker integrations

## Key Deliverables
1. **Project Structure**: Monorepo layout with all necessary config files
2. **Docker Setup**: Traefik + FastAPI containers with proper networking
3. **FastAPI App**: Health endpoint, webhook receiver, database initialization
4. **Database**: SQLite with PreviewEnvironment model
5. **Service Stubs**: GitHubClient and DockerManager with placeholder methods
6. **Documentation**: README with setup and testing instructions

## Technical Requirements
- Python 3.12+
- FastAPI with async support
- SQLAlchemy 2.0+ with async engine
- Traefik v3.0 for reverse proxy
- Docker Compose for orchestration
- All code must be type-hinted
- Follow PEP 8 style

## Tools & Skills You'll Use
- **context7 MCP**: For FastAPI, SQLAlchemy, Traefik, and Docker documentation
- **web-research**: If you need to look up specific implementation details
- **Test-driven approach**: Write tests as you implement each component

## Acceptance Criteria
The following must work when you're done:

1. `docker-compose up --build` starts all services without errors
2. Health check responds: `curl http://ephemeral.local/health` returns `{"status":"ok","version":"0.1.0"}`
3. Webhook endpoint accepts payloads: `curl -X POST http://ephemeral.local/webhook` with JSON returns `{"status":"received",...}`
4. Traefik dashboard accessible at `http://localhost:8080`
5. Database tables created: `preview_environments` table exists
6. All services running: `docker-compose ps` shows ephemeral and traefik as "running"

## Progress Reporting
As you complete each task in the plan:
1. Mark the task as complete in the plan file
2. Commit your changes with descriptive messages
3. If you hit a blocker, document it clearly

## Out of Scope (Phase 2+)
- GitHub App authentication (Phase 2)
- Actual Docker image building and container management (Phase 3)
- Frontend dashboard (Phase 5)
- Installer script (Phase 5)

## Success Metrics
When you're done:
- All 7 tasks in the plan are marked complete
- All acceptance criteria pass
- Code is committed to the main branch
- README has clear setup instructions

## Questions?
If anything is unclear, refer to the plan file first. If still unclear, document your assumptions and proceed.

---

**Ready to build! 🚀**
