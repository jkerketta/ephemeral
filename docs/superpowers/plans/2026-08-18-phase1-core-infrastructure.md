# Phase 1: Core Infrastructure - Implementation Plan

## Overview
Ephemeral is a self-hosted PR sandbox orchestrator that automatically spins up preview environments for GitHub PRs. Phase 1 establishes the foundation with Docker Compose, Traefik reverse proxy, FastAPI backend, database models, and service stubs.

## Task 1: Project Structure and Configuration Files
- [x] Create directory structure (backend, frontend, installer, traefik, docs)
- [x] Create `.env.example` with database and service configuration
- [x] Create `backend/requirements.txt` with Python dependencies
- [x] Create `backend/app/config.py` with settings class

## Task 2: Docker Compose Setup with Traefik
- [x] Create `docker-compose.yml` with ephemeral backend and Traefik services
- [x] Create `traefik/traefik.yml` static configuration
- [x] Create `backend/Dockerfile` for the FastAPI application
- [x] Create placeholder Dockerfiles for frontend and installer

## Task 3: FastAPI Backend Skeleton
- [x] Create `backend/app/__init__.py`
- [x] Create `backend/app/main.py` with FastAPI application instance
- [x] Create `backend/app/database.py` with async SQLAlchemy engine and session
- [x] Create `backend/app/routers/__init__.py`

## Task 4: Webhook Endpoint Placeholder
- [x] Create `backend/app/routers/health.py` with health check endpoint
- [x] Create `backend/app/routers/webhook.py` with webhook placeholder
- [x] Create `backend/app/schemas.py` for request/response models

## Task 5: Database Models
- [x] Create `backend/app/models.py` with SQLAlchemy async models
- [x] Define PreviewEnvironment model with required fields
- [x] Add model imports to database initialization

## Task 6: Service Stubs
- [x] Create `backend/app/services/__init__.py`
- [x] Create `backend/app/services/github.py` with GitHub API stub
- [x] Create `backend/app/services/docker.py` with Docker API stub

## Task 7: Final Validation and Documentation
- [x] Verify all imports resolve correctly
- [x] Create plan completion entry
- [x] Test Docker Compose build

## Acceptance Criteria
1. `docker-compose up --build` starts all services without errors
2. Health check: `curl http://ephemeral.local/health` returns `{"status":"ok","version":"0.1.0"}`
3. Webhook: `curl -X POST http://ephemeral.local/webhook` with JSON returns `{"status":"received",...}`
4. Traefik dashboard: `http://localhost:8080` accessible
5. Database: `preview_environments` table exists
6. Services: `docker-compose ps` shows ephemeral and traefik as "running"
