# Phase 2: GitHub Integration - Implementation Brief

## Context
You are implementing Phase 2 of Ephemeral, a self-hosted PR sandbox orchestrator. Phase 1 established the foundation (FastAPI backend, Docker/Traefik setup, database models). Phase 2 adds GitHub App integration: authentication, webhook verification, and PR comment management.

## Implementation Plan
Follow the detailed plan at: `docs/superpowers/plans/2026-08-18-phase2-github-integration.md`

## Key Deliverables
1. **GitHub App Authentication** - JWT generation + installation token exchange with caching
2. **Webhook Signature Verification** - HMAC-SHA256 validation to reject unauthorized webhooks
3. **PR Comment Management** - Post/update comments on PRs with preview URLs
4. **Webhook Event Handler** - Parse and route GitHub events (pull_request, installation)
5. **Preview Lifecycle Stubs** - Placeholder functions for Phase 3 (create/teardown preview)
6. **Configuration** - Add GitHub App settings to config.py and .env.example
7. **Dependencies** - Add PyJWT and cryptography to requirements.txt
8. **Tests** - Unit tests for GitHub service methods (>80% coverage)

## Technical Requirements
- Python 3.12+
- Use PyJWT for JWT generation (RS256 algorithm)
- Use httpx for async HTTP requests to GitHub API
- Use hmac + hashlib for signature verification
- All methods must be async where I/O is involved
- Type hints required throughout
- Follow existing code patterns from Phase 1

## Tools & Skills
- **context7 MCP**: For GitHub API docs, PyJWT docs, httpx docs
- **web-research**: If you need to look up specific implementation details
- **pytest**: For testing

## Acceptance Criteria
When done, all of these must work:
1. JWT generation works with RSA private key
2. Installation token exchange succeeds and tokens are cached
3. Webhook signature verification rejects invalid signatures
4. PR comments can be posted and updated
5. Webhook endpoint routes events correctly
6. All tests pass with >80% coverage
7. Configuration loads from environment variables
8. .env.example documents all required fields

## Progress Reporting
As you complete each task in the plan:
1. Mark the task as complete in the plan file
2. Commit your changes with descriptive messages
3. If you hit a blocker, document it clearly

## Out of Scope (Phase 3+)
- Actual Docker image building
- Container management
- Traefik label management
- Preview URL generation

## Success Metrics
When you're done:
- All 8 tasks in the plan are marked complete
- All acceptance criteria pass
- Code is committed to the main branch
- Tests pass with good coverage
- PR is opened for review

## Questions?
If anything is unclear, refer to the plan file first. If still unclear, document your assumptions and proceed.

---

**Ready to build! 🚀**
