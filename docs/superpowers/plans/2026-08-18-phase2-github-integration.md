# Phase 2: GitHub Integration - Implementation Plan

## Overview
Add GitHub App integration to Ephemeral: JWT authentication, webhook signature verification, PR comment management, and event routing.

## Task 1: Add Dependencies
- [x] Add `PyJWT[crypto]>=2.9.0` to requirements.txt
- [x] Add `cryptography>=43.0.0` to requirements.txt
- [x] Add `pytest`, `pytest-asyncio`, `pytest-cov` for testing

## Task 2: Configuration
- [x] Add `github_app_client_id` to config.py
- [x] Add `github_api_base_url` to config.py (default: https://api.github.com)
- [x] Update `.env.example` with new fields

## Task 3: GitHub Service Implementation
- [x] Implement `generate_jwt()` - RS256 JWT with 10min expiry and caching
- [x] Implement `get_installation_token()` - exchange JWT for installation access token with caching
- [x] Implement `validate_webhook_signature()` - HMAC-SHA256 verification
- [x] Implement `post_pr_comment()` - create comment on PR
- [x] Implement `update_pr_comment()` - update existing comment
- [x] Implement `get_pr_details()` - fetch PR metadata from API
- [x] Implement `create_commit_status()` - post commit status
- [x] Add preview lifecycle stubs (create_preview, teardown_preview)

## Task 4: Schemas
- [x] Add `PRCommentRequest` schema
- [x] Add `PRCommentResponse` schema
- [x] Add `WebhookEvent` schema for parsed events

## Task 5: Webhook Router
- [x] Add signature verification using `X-Hub-Signature-256` header
- [x] Parse event type from `X-GitHub-Event` header
- [x] Route `pull_request` events (opened, synchronize, closed)
- [x] Route `installation` events (created, deleted)

## Task 6: Tests
- [x] Test JWT generation with mocked RSA key
- [x] Test JWT caching and refresh after expiry
- [x] Test installation token exchange and caching
- [x] Test webhook signature verification (valid, invalid, missing, bad format)
- [x] Test PR comment posting, updating, and error handling
- [x] Test PR details fetching and commit status creation
- [x] Test webhook event parsing and routing
- [x] 30 tests passing, GitHub service 96% coverage

## Acceptance Criteria
1. [x] JWT generation works with RSA private key
2. [x] Installation token exchange succeeds and tokens are cached
3. [x] Webhook signature verification rejects invalid signatures
4. [x] PR comments can be posted and updated
5. [x] Webhook endpoint routes events correctly
6. [x] All tests pass with >80% coverage on core services
7. [x] Configuration loads from environment variables
8. [x] `.env.example` documents all required fields
