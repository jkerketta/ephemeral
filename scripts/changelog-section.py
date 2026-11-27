#!/usr/bin/env python3
"""Print one version's section of CHANGELOG.md (release notes, W3.2).

Usage: scripts/changelog-section.py VERSION [CHANGELOG]

VERSION may carry a leading "v". The section starts at a heading such as
``## [0.1.0] - 2026-11-30`` (brackets optional) and ends before the next
``## `` heading; trailing link reference definitions (``[0.1.0]: https://...``)
are dropped. A prerelease (``0.2.0-rc.1``) without its own section falls
back to its core version's section (``0.2.0``). Exits 1 when no non-empty
section exists, so the release workflow fails instead of publishing empty
notes.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_LINK_REF_RE = re.compile(r"^\[[^\]]+\]:\s*\S+")


def _heading_re(version: str) -> re.Pattern[str]:
    return re.compile(rf"^##\s+\[?v?{re.escape(version)}\]?(?=\s|$)")


def find_section(text: str, version: str) -> str | None:
    """The body of ``version``'s section, stripped; None if absent or empty."""
    lines = text.splitlines()
    heading = _heading_re(version)
    start = next((i for i, line in enumerate(lines) if heading.match(line)), None)
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start + 1:]:
        if line.startswith("## ") or line.startswith("# "):
            break
        body.append(line)
    while body and (not body[-1].strip() or _LINK_REF_RE.match(body[-1])):
        body.pop()
    while body and not body[0].strip():
        body.pop(0)
    return "\n".join(body) if body else None


def section_for(text: str, version: str) -> str | None:
    version = version.strip().removeprefix("v")
    found = find_section(text, version)
    core = version.split("-", 1)[0]
    if found is None and core != version:
        found = find_section(text, core)
    return found


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    path = Path(argv[1] if len(argv) == 2 else "CHANGELOG.md")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return 1
    section = section_for(text, argv[0])
    if section is None:
        print(
            f"{path} has no non-empty '## [{argv[0].removeprefix('v')}]' section",
            file=sys.stderr,
        )
        return 1
    print(section)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
