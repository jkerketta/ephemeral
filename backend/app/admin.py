"""Operator admin commands, run inside the backend container.

    python -m app.admin previews [--json]
    python -m app.admin destroy <owner/repo> <n>
    python -m app.admin rebuild <owner/repo> <n>
    python -m app.admin jobs [--json] [--limit N]
    python -m app.admin reconcile

The host CLI (``ephemeral previews`` etc.) passes through to these via
``docker compose exec``. Nothing here starts the web app or its
background loops: ``destroy``/``rebuild`` only enqueue a durable job
(``app.services.jobs.enqueue``) that the running backend's worker picks up.

Exit codes: 0 ok, 1 usage error or preview not found.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import re
import sys
from collections.abc import Sequence
from datetime import datetime
from typing import Any, TextIO

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Job, PreviewEnvironment
from app.services import jobs as jobs_service

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_REASON_MAX = 60


class UsageError(Exception):
    """Bad arguments or a missing preview (exit code 1)."""


def _sha7(sha: str | None) -> str:
    return (sha or "")[:7] or "-"


def _short(text: str | None, limit: int = _REASON_MAX) -> str:
    if not text:
        return "-"
    first = text.strip().splitlines()[0] if text.strip() else ""
    if len(first) > limit:
        return first[: limit - 1] + "…"
    return first or "-"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(cell)) for w, cell in zip(widths, row)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths)).rstrip()]
    for row in rows:
        lines.append("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())
    return "\n".join(lines)


def _parse_target(repo: str, number: str) -> tuple[str, int]:
    if not _REPO_RE.fullmatch(repo):
        raise UsageError(f"invalid repository {repo!r} (expected owner/repo)")
    try:
        pr = int(number)
    except ValueError:
        raise UsageError(f"invalid PR number {number!r}") from None
    if pr <= 0:
        raise UsageError(f"invalid PR number {number!r}")
    return repo, pr


async def _find_preview(
    session: AsyncSession, repo: str, pr: int
) -> PreviewEnvironment | None:
    # GitHub names are case-insensitive; rows keep the spelling GitHub sent.
    result = await session.execute(
        select(PreviewEnvironment).where(
            func.lower(PreviewEnvironment.repository) == repo.lower(),
            PreviewEnvironment.pr_number == pr,
        )
    )
    return result.scalars().first()


# --- commands -------------------------------------------------------------


async def cmd_previews(session: AsyncSession, args: argparse.Namespace, out: TextIO) -> int:
    result = await session.execute(
        select(PreviewEnvironment).order_by(
            PreviewEnvironment.repository, PreviewEnvironment.pr_number
        )
    )
    previews = list(result.scalars().all())
    if args.json:
        payload = [
            {
                "repository": p.repository,
                "pr_number": p.pr_number,
                "status": p.status,
                "branch": p.branch,
                "commit_sha": p.commit_sha,
                "served_sha": p.served_sha,
                "url": p.url,
                "failure_reason": p.failure_reason,
                "created_at": _iso(p.created_at),
                "updated_at": _iso(p.updated_at),
            }
            for p in previews
        ]
        print(json.dumps(payload, indent=2), file=out)
        return 0
    if not previews:
        print("No previews.", file=out)
        return 0
    rows = [
        [
            p.repository,
            str(p.pr_number),
            p.status,
            _sha7(p.served_sha),
            p.url or "-",
            _iso(p.updated_at) or "-",
            _short(p.failure_reason),
        ]
        for p in previews
    ]
    headers = ("REPO", "PR", "STATUS", "SERVED", "URL", "UPDATED", "FAILURE")
    print(_table(headers, rows), file=out)
    return 0


async def cmd_destroy(session: AsyncSession, args: argparse.Namespace, out: TextIO) -> int:
    repo, pr = _parse_target(args.repo, args.number)
    row = await _find_preview(session, repo, pr)
    job = await jobs_service.enqueue(
        session,
        repository=row.repository if row is not None else repo,
        pr_number=pr,
        kind="destroy",
        reason="admin",
    )
    await session.commit()
    note = "" if row is not None else " (no preview row; teardown is best-effort)"
    print(f"Enqueued destroy job {job.id} for {repo}#{pr}{note}", file=out)
    return 0


async def cmd_rebuild(session: AsyncSession, args: argparse.Namespace, out: TextIO) -> int:
    repo, pr = _parse_target(args.repo, args.number)
    row = await _find_preview(session, repo, pr)
    if row is None:
        raise UsageError(f"no preview found for {repo}#{pr}")
    job = await jobs_service.enqueue(
        session,
        repository=row.repository,
        pr_number=pr,
        kind="upsert",
        branch=row.branch,
        sha=row.commit_sha,
        reason="admin",
    )
    await session.commit()
    print(
        f"Enqueued upsert job {job.id} for {row.repository}#{pr} "
        f"at {_sha7(row.commit_sha)}",
        file=out,
    )
    return 0


async def cmd_jobs(session: AsyncSession, args: argparse.Namespace, out: TextIO) -> int:
    if args.limit <= 0:
        raise UsageError("--limit must be positive")
    result = await session.execute(
        select(Job).order_by(Job.id.desc()).limit(args.limit)
    )
    rows = list(result.scalars().all())
    if args.json:
        payload = [
            {
                "id": j.id,
                "kind": j.kind,
                "repository": j.repository,
                "pr_number": j.pr_number,
                "status": j.status,
                "attempts": j.attempts,
                "sha": j.sha,
                "reason": j.reason,
                "branch": j.branch,
                "last_error": j.last_error,
                "created_at": _iso(j.created_at),
                "updated_at": _iso(j.updated_at),
            }
            for j in rows
        ]
        print(json.dumps(payload, indent=2), file=out)
        return 0
    if not rows:
        print("No jobs.", file=out)
        return 0
    table_rows = [
        [
            str(j.id),
            j.kind,
            j.reason or "-",
            j.repository,
            str(j.pr_number),
            j.status,
            str(j.attempts),
            _sha7(j.sha),
            _iso(j.created_at) or "-",
            _short(j.last_error),
        ]
        for j in rows
    ]
    headers = ("ID", "KIND", "REASON", "REPO", "PR", "STATUS", "TRIES", "SHA", "CREATED", "ERROR")
    print(_table(headers, table_rows), file=out)
    return 0


async def cmd_reconcile(_session: AsyncSession, _args: argparse.Namespace, out: TextIO) -> int:
    from app.services import reconciler

    run_once = getattr(reconciler, "run_once", None)
    if run_once is None:
        print("reconciler not available", file=out)
        return 1
    result: Any = run_once()
    if inspect.isawaitable(result):
        result = await result
    print(
        "Reconcile pass complete" + (f": {result}" if result is not None else "."),
        file=out,
    )
    return 0


COMMANDS = {
    "previews": cmd_previews,
    "destroy": cmd_destroy,
    "rebuild": cmd_rebuild,
    "jobs": cmd_jobs,
    "reconcile": cmd_reconcile,
}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m app.admin", description="Ephemeral admin commands")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    p = sub.add_parser("previews", help="List previews")
    p.add_argument("--json", action="store_true")
    for name, helptext in (
        ("destroy", "Enqueue a destroy job for a PR preview"),
        ("rebuild", "Enqueue an upsert job at the preview's recorded commit"),
    ):
        p = sub.add_parser(name, help=helptext)
        p.add_argument("repo", help="owner/repo")
        p.add_argument("number", help="PR number")
    p = sub.add_parser("jobs", help="List recent jobs")
    p.add_argument("--json", action="store_true")
    p.add_argument("--limit", type=int, default=20)
    sub.add_parser("reconcile", help="Run one reconciler pass")
    return parser


async def run(
    argv: Sequence[str],
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Parse ``argv`` and run one admin command; returns the exit code."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        args = build_parser().parse_args(list(argv))
        if session_factory is None:
            from app.database import async_session

            session_factory = async_session
        async with session_factory() as session:
            return await COMMANDS[args.command](session, args, out)
    except UsageError as exc:
        print(f"error: {exc}", file=err)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(run(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
