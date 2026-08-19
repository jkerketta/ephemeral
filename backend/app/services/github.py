"""GitHub API integration service stub.

In Phase 2+ this will handle:
- GitHub App authentication (JWT + installation tokens)
- Webhook signature validation
- PR status checks and comments
- Repository and PR metadata fetching
"""

from dataclasses import dataclass


@dataclass
class GitHubService:
    """Stub for GitHub API operations."""

    app_id: str = ""
    private_key_path: str = ""
    webhook_secret: str = ""

    async def validate_webhook_signature(self, payload: bytes, signature: str) -> bool:
        """Validate HMAC-SHA256 webhook signature. Stub returns False."""
        # Phase 2: Implement HMAC validation
        return False

    async def get_pr_details(self, owner: str, repo: str, pr_number: int) -> dict:
        """Fetch PR details from GitHub API. Stub returns empty dict."""
        # Phase 2: Implement with httpx + installation token
        return {}

    async def create_commit_status(
        self,
        owner: str,
        repo: str,
        sha: str,
        state: str,
        description: str,
    ) -> None:
        """Post commit status to GitHub. Stub is a no-op."""
        # Phase 2: Implement with httpx + installation token
        return
