"""GitHub API integration service.

Handles GitHub App authentication, webhook signature verification,
PR comment management, and event routing.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from pathlib import Path

import httpx
import jwt

from app.config import Settings, get_settings


class GitHubServiceError(Exception):
    """Base exception for GitHub service errors."""


class WebhookVerificationError(GitHubServiceError):
    """Raised when webhook signature verification fails."""


class GitHubAPIError(GitHubServiceError):
    """Raised when a GitHub API call fails."""


class GitHubService:
    """GitHub API integration service."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._private_key: str | None = None
        self._jwt_token: str | None = None
        self._jwt_expires_at: float = 0.0
        self._installation_tokens: dict[int, _CachedToken] = {}

    def _load_private_key(self) -> str:
        """Load the RSA private key from disk."""
        if self._private_key is not None:
            return self._private_key
        key_path = Path(self._settings.github_app_private_key_path)
        if not key_path.exists():
            raise GitHubServiceError(
                f"Private key not found at {key_path}"
            )
        self._private_key = key_path.read_text()
        return self._private_key

    def generate_jwt(self) -> str:
        """Generate a short-lived JWT for GitHub App authentication.

        The JWT is valid for 10 minutes (GitHub's maximum).
        Subsequent calls return the cached token until near expiry.
        """
        now = time.time()
        if self._jwt_token and now < self._jwt_expires_at:
            return self._jwt_token

        private_key = self._load_private_key()
        now_int = int(now)
        payload = {
            "iat": now_int,
            "exp": now_int + 600,  # 10 minutes
            "iss": self._settings.github_app_id,
        }
        self._jwt_token = jwt.encode(payload, private_key, algorithm="RS256")
        self._jwt_expires_at = now_int + 540  # refresh 1 min early
        return self._jwt_token

    async def get_installation_token(self, installation_id: int) -> str:
        """Exchange JWT for an installation access token.

        Tokens are cached and reused until near expiry.
        """
        now = time.time()
        cached = self._installation_tokens.get(installation_id)
        if cached and now < cached.expires_at:
            return cached.token

        jwt_token = self.generate_jwt()
        url = (
            f"{self._settings.github_api_base_url}"
            f"/app/installations/{installation_id}/access_tokens"
        )
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {jwt_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            if response.status_code != 201:
                raise GitHubAPIError(
                    f"Failed to get installation token: "
                    f"{response.status_code} {response.text}"
                )
            data = response.json()
            self._installation_tokens[installation_id] = _CachedToken(
                token=data["token"],
                expires_at=now + data.get("expires_in", 3600) - 60,
            )
            return data["token"]

    def validate_webhook_signature(
        self, payload: bytes, signature_header: str
    ) -> bool:
        """Validate HMAC-SHA256 webhook signature.

        Args:
            payload: The raw request body bytes.
            signature_header: The value of the X-Hub-Signature-256 header.

        Returns:
            True if signature is valid.

        Raises:
            WebhookVerificationError: If signature is missing or invalid.
        """
        if not signature_header:
            raise WebhookVerificationError("Missing signature header")

        if not signature_header.startswith("sha256="):
            raise WebhookVerificationError("Invalid signature format")

        expected_sig = signature_header[7:]  # strip "sha256="
        computed = hmac.new(
            self._settings.github_webhook_secret.encode("utf-8"),
            payload,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected_sig, computed):
            raise WebhookVerificationError("Invalid signature")
        return True

    async def post_pr_comment(
        self, owner: str, repo: str, pr_number: int, body: str
    ) -> dict:
        """Post a comment on a pull request.

        Returns the created comment data from the GitHub API.
        """
        token = await self._get_token_for_repo(owner, repo)
        url = (
            f"{self._settings.github_api_base_url}"
            f"/repos/{owner}/{repo}/issues/{pr_number}/comments"
        )
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                json={"body": body},
            )
            if response.status_code not in (200, 201):
                raise GitHubAPIError(
                    f"Failed to post comment: "
                    f"{response.status_code} {response.text}"
                )
            return response.json()

    async def update_pr_comment(
        self,
        owner: str,
        repo: str,
        comment_id: int,
        body: str,
    ) -> dict:
        """Update an existing PR comment.

        Returns the updated comment data from the GitHub API.
        """
        token = await self._get_token_for_repo(owner, repo)
        url = (
            f"{self._settings.github_api_base_url}"
            f"/repos/{owner}/{repo}/issues/comments/{comment_id}"
        )
        async with httpx.AsyncClient() as client:
            response = await client.patch(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                json={"body": body},
            )
            if response.status_code != 200:
                raise GitHubAPIError(
                    f"Failed to update comment: "
                    f"{response.status_code} {response.text}"
                )
            return response.json()

    async def get_pr_details(self, owner: str, repo: str, pr_number: int) -> dict:
        """Fetch PR details from GitHub API."""
        token = await self._get_token_for_repo(owner, repo)
        url = (
            f"{self._settings.github_api_base_url}"
            f"/repos/{owner}/{repo}/pulls/{pr_number}"
        )
        async with httpx.AsyncClient() as client:
            response = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            if response.status_code != 200:
                raise GitHubAPIError(
                    f"Failed to get PR details: "
                    f"{response.status_code} {response.text}"
                )
            return response.json()

    async def create_commit_status(
        self,
        owner: str,
        repo: str,
        sha: str,
        state: str,
        description: str,
        target_url: str | None = None,
    ) -> None:
        """Post commit status to GitHub."""
        token = await self._get_token_for_repo(owner, repo)
        url = (
            f"{self._settings.github_api_base_url}"
            f"/repos/{owner}/{repo}/statuses/{sha}"
        )
        payload: dict = {
            "state": state,
            "description": description,
            "context": "ephemeral/preview",
        }
        if target_url:
            payload["target_url"] = target_url
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                },
                json=payload,
            )
            if response.status_code not in (200, 201):
                raise GitHubAPIError(
                    f"Failed to create commit status: "
                    f"{response.status_code} {response.text}"
                )

    async def _get_token_for_repo(self, owner: str, repo: str) -> str:
        """Get an installation token for a repository.

        Fetches the installation ID for the repo, then exchanges
        for an access token.
        """
        jwt_token = self.generate_jwt()
        url = (
            f"{self._settings.github_api_base_url}"
            f"/repos/{owner}/{repo}/installation"
        )
        async with httpx.AsyncClient() as client:
            response = await client.get(
                url,
                headers={
                    "Authorization": f"Bearer {jwt_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
            if response.status_code != 200:
                raise GitHubAPIError(
                    f"Failed to get installation for {owner}/{repo}: "
                    f"{response.status_code} {response.text}"
                )
            installation_id = response.json()["id"]
        return await self.get_installation_token(installation_id)

    # --- Preview lifecycle stubs (Phase 3) ---

    async def create_preview(
        self, owner: str, repo: str, pr_number: int, branch: str, commit_sha: str
    ) -> dict:
        """Create a preview environment for a PR.

        Phase 3 will implement Docker container creation.
        """
        return {
            "status": "pending",
            "message": "Preview creation will be implemented in Phase 3",
        }

    async def teardown_preview(self, preview_id: str) -> dict:
        """Tear down a preview environment.

        Phase 3 will implement Docker container cleanup.
        """
        return {
            "status": "pending",
            "message": "Preview teardown will be implemented in Phase 3",
        }


class _CachedToken:
    """Internal cache entry for an installation access token."""

    __slots__ = ("token", "expires_at")

    def __init__(self, token: str, expires_at: float) -> None:
        self.token = token
        self.expires_at = expires_at
