"""Release plumbing (W3.2, W3.3, W3.7): changelog extraction, the release
workflow, the dev compose override and Dependabot."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _load_changelog_script():
    spec = importlib.util.spec_from_file_location(
        "changelog_section", REPO_ROOT / "scripts" / "changelog-section.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CHANGELOG = """\
# Changelog

## [Unreleased]

- Nothing yet.

## [0.2.0] - 2026-12-10

### Added

- Thing two.

## [0.1.0] - 2026-11-30

- First public release.
- Uses `## headings` inline, harmlessly.

[0.2.0]: https://github.com/jkerketta/ephemeral/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/jkerketta/ephemeral/releases/tag/v0.1.0
"""


@pytest.fixture(scope="module")
def changelog():
    return _load_changelog_script()


class TestChangelogSection:
    def test_middle_section(self, changelog) -> None:
        assert changelog.section_for(CHANGELOG, "0.2.0") == "### Added\n\n- Thing two."

    def test_last_section_drops_link_references(self, changelog) -> None:
        assert changelog.section_for(CHANGELOG, "v0.1.0") == (
            "- First public release.\n- Uses `## headings` inline, harmlessly."
        )

    def test_prerelease_falls_back_to_core_version(self, changelog) -> None:
        assert changelog.section_for(CHANGELOG, "0.2.0-rc.1") == "### Added\n\n- Thing two."

    def test_exact_prerelease_section_wins(self, changelog) -> None:
        text = CHANGELOG.replace("## [0.2.0]", "## [0.2.0-rc.1] - x\n\n- rc notes\n\n## [0.2.0]")
        assert changelog.section_for(text, "0.2.0-rc.1") == "- rc notes"

    @pytest.mark.parametrize("version", ["0.3.0", "0.1", "0.1.0.1", "1.0.0"])
    def test_missing_section(self, changelog, version) -> None:
        assert changelog.section_for(CHANGELOG, version) is None

    def test_no_prefix_match(self, changelog) -> None:
        """0.1.0 must not match a 0.1.0-rc.1 or 0.1.01 heading."""
        text = "## [0.1.0-rc.1]\n\n- rc\n\n## [0.1.01]\n\n- typo\n"
        assert changelog.section_for(text, "0.1.0") is None

    def test_empty_section_is_missing(self, changelog) -> None:
        assert changelog.section_for("## [0.1.0]\n\n## [0.0.9]\n- x\n", "0.1.0") is None

    def test_unbracketed_heading(self, changelog) -> None:
        assert changelog.section_for("## 1.0.0 — 2026-08-23\n\n- old\n", "1.0.0") == "- old"

    def test_cli_exit_codes(self, tmp_path: Path) -> None:
        path = tmp_path / "CHANGELOG.md"
        path.write_text(CHANGELOG)
        script = str(REPO_ROOT / "scripts" / "changelog-section.py")
        ok = subprocess.run(
            [sys.executable, script, "v0.2.0", str(path)], capture_output=True, text=True
        )
        assert ok.returncode == 0 and ok.stdout == "### Added\n\n- Thing two.\n"
        missing = subprocess.run(
            [sys.executable, script, "9.9.9", str(path)], capture_output=True, text=True
        )
        assert missing.returncode == 1 and "9.9.9" in missing.stderr
        unreadable = subprocess.run(
            [sys.executable, script, "0.1.0", str(tmp_path / "nope.md")],
            capture_output=True, text=True,
        )
        assert unreadable.returncode == 1
        usage = subprocess.run([sys.executable, script], capture_output=True, text=True)
        assert usage.returncode == 2


@pytest.fixture(scope="module")
def release() -> dict:
    return yaml.safe_load((WORKFLOWS / "release.yml").read_text())


def _steps(release: dict) -> list[dict]:
    return release["jobs"]["release"]["steps"]


def _step(release: dict, uses_prefix: str) -> dict:
    return next(s for s in _steps(release) if s.get("uses", "").startswith(uses_prefix))


class TestReleaseWorkflow:
    def test_triggers_on_v_tags_only(self, release) -> None:
        on = release.get("on", release.get(True))  # PyYAML reads `on` as True
        assert on == {"push": {"tags": ["v*"]}}

    def test_minimal_permissions_and_concurrency(self, release) -> None:
        assert release["permissions"] == {"contents": "read"}
        assert release["jobs"]["release"]["permissions"] == {
            "contents": "write",
            "packages": "write",
            "id-token": "write",  # keyless signing, this job only
        }
        assert release["concurrency"]["cancel-in-progress"] is False
        assert "github.ref" in release["concurrency"]["group"]

    def test_publish_job_runs_in_the_release_environment(self, release) -> None:
        assert release["jobs"]["release"]["environment"] == "release"

    def test_image_is_signed_and_verified_by_digest(self, release) -> None:
        steps = _steps(release)
        names = [s.get("name") or s.get("uses", "") for s in steps]
        build = next(i for i, s in enumerate(steps) if s.get("id") == "build")
        installer = next(i for i, n in enumerate(names) if n.startswith("sigstore/cosign-installer@"))
        sign = names.index("Sign the image (keyless)")
        verify = names.index("Verify the signature")
        logout = names.index("Check anonymous pull")
        assert build < installer < sign < verify < logout  # sign while logged in
        sign_step, verify_step = steps[sign], steps[verify]
        assert 'cosign sign --yes "${IMAGE}@${DIGEST}"' in sign_step["run"]
        assert sign_step["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
        assert "https://github.com/${WORKFLOW_REF}" in verify_step["run"]
        assert verify_step["env"]["WORKFLOW_REF"] == "${{ github.workflow_ref }}"
        assert "token.actions.githubusercontent.com" in verify_step["run"]

    def test_release_notes_carry_digest_and_verify_command(self, release) -> None:
        step = next(s for s in _steps(release) if s.get("name") == "Create GitHub Release")
        assert step["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
        run = step["run"]
        assert "Digest: \\`${DIGEST}\\`" in run
        assert 'echo "cosign verify ${IMAGE}@${DIGEST}' in run
        assert "--certificate-identity https://github.com/${WORKFLOW_REF}" in run
        assert "--certificate-oidc-issuer https://token.actions.githubusercontent.com" in run


_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*(?P<ref>\S+)(?P<rest>.*)$")


@pytest.mark.parametrize("workflow", ["ci.yml", "release.yml"])
def test_actions_pinned_to_commit_shas(workflow: str) -> None:
    """M1: every action is pinned to a full commit SHA with a version comment
    (tags are mutable; Dependabot keeps SHA pins and comments up to date)."""
    lines = [m for line in (WORKFLOWS / workflow).read_text().splitlines() if (m := _USES.match(line))]
    assert lines
    for match in lines:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", match["ref"]), match.group(0)
        assert re.fullmatch(r"\s+# v\d+\.\d+\.\d+", match["rest"]), match.group(0)


@pytest.mark.parametrize("workflow", ["ci.yml", "release.yml"])
def test_no_expressions_inside_run_blocks(workflow: str) -> None:
    """Template injection: ${{ }} values reach run: scripts only via env."""
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text())
    for job in doc["jobs"].values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", ""), step.get("name")


@pytest.mark.parametrize("workflow", ["ci.yml", "release.yml"])
def test_checkouts_do_not_persist_credentials(workflow: str) -> None:
    doc = yaml.safe_load((WORKFLOWS / workflow).read_text())
    for job in doc["jobs"].values():
        for step in job["steps"]:
            if step.get("uses", "").startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False


def test_ci_is_read_only() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    assert ci["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in ci["jobs"].values())

    def test_build_push_contract(self, release) -> None:
        _step(release, "docker/setup-buildx-action@")
        build = _step(release, "docker/build-push-action@")["with"]
        assert build["platforms"] == "linux/amd64"
        assert build["provenance"] == "mode=max"
        assert build["sbom"] is True
        assert build["push"] is True
        assert build["context"] == "./backend"
        labels = build["labels"]
        for key in ("source", "licenses=Apache-2.0", "version", "revision"):
            assert f"org.opencontainers.image.{key}" in labels
        assert "EPHEMERAL_VERSION=" in build["build-args"]

    def test_release_step_uses_changelog_and_prerelease_flag(self, release) -> None:
        run = next(s for s in _steps(release) if s.get("name") == "Create GitHub Release")["run"]
        assert "--prerelease" in run and "--notes-file" in run
        assert "install-command" in run  # W3.4 string in the notes

    def _run_meta(self, release, tmp_path: Path, tag: str, owner: str, version: str):
        meta = next(s for s in _steps(release) if s.get("id") == "meta")
        (tmp_path / "backend" / "app").mkdir(parents=True)
        (tmp_path / "backend" / "app" / "__init__.py").write_text(
            f'"""x."""\n\n__version__ = "{version}"\n'
        )
        (tmp_path / "scripts").mkdir()
        shutil.copy(REPO_ROOT / "scripts" / "changelog-section.py", tmp_path / "scripts")
        (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
        runner_temp = tmp_path / "runner-temp"
        runner_temp.mkdir()
        out = runner_temp / "out"
        env = {
            **os.environ, "TAG": tag, "OWNER": owner,
            "GITHUB_OUTPUT": str(out), "RUNNER_TEMP": str(runner_temp),
        }
        proc = subprocess.run(
            ["bash", "-c", meta["run"]], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        return proc, (out.read_text() if out.exists() else "")

    def test_meta_step_stable_release(self, release, tmp_path) -> None:
        proc, out = self._run_meta(release, tmp_path, "v0.2.0", "JKerketta", "0.2.0")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "image=ghcr.io/jkerketta/ephemeral-backend\n" in out
        assert "prerelease=false" in out
        assert "ghcr.io/jkerketta/ephemeral-backend:0.2.0\nghcr.io/jkerketta/ephemeral-backend:latest\n" in out
        assert (tmp_path / "runner-temp" / "changelog.md").read_text() == "### Added\n\n- Thing two.\n"

    def test_meta_step_prerelease_skips_latest(self, release, tmp_path) -> None:
        proc, out = self._run_meta(release, tmp_path, "v0.2.0-rc.1", "jkerketta", "0.2.0-rc.1")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "prerelease=true" in out
        assert ":latest" not in out

    def test_meta_step_rejects_tag_version_mismatch(self, release, tmp_path) -> None:
        proc, _ = self._run_meta(release, tmp_path, "v0.3.0", "jkerketta", "0.2.0")
        assert proc.returncode == 1
        assert "does not match" in proc.stdout

    def test_meta_step_requires_changelog_section(self, release, tmp_path) -> None:
        proc, _ = self._run_meta(release, tmp_path, "v0.9.0", "jkerketta", "0.9.0")
        assert proc.returncode == 1


class TestDevComposeOverride:
    def test_builds_backend_and_guard_from_one_local_image(self) -> None:
        dev = yaml.safe_load((REPO_ROOT / "docker-compose.dev.yml").read_text())
        services = dev["services"]
        assert set(services) == {"ephemeral", "egress-guard"}
        for name in services:
            assert services[name]["build"] == "./backend"
        tags = {services[name]["image"] for name in services}
        assert len(tags) == 1
        (tag,) = tags
        assert "/" not in tag.split(":")[0]  # local tag, never a registry push target

    def test_ci_lint_validates_both_compose_combinations(self) -> None:
        ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
        script = "\n".join(s.get("run", "") for s in ci["jobs"]["lint"]["steps"])
        assert "docker compose config -q" in script
        assert "-f docker-compose.yml -f docker-compose.dev.yml config -q" in script
        assert "scripts/changelog-section.py" in script


def test_dependabot_ecosystems() -> None:
    config = yaml.safe_load((REPO_ROOT / ".github" / "dependabot.yml").read_text())
    assert config["version"] == 2
    entries = {(u["package-ecosystem"], u["directory"]) for u in config["updates"]}
    assert entries == {
        ("pip", "/backend"),
        ("docker", "/backend"),
        ("github-actions", "/"),
        ("docker-compose", "/"),
    }
    for update in config["updates"]:
        assert update["schedule"]["interval"] == "weekly"
    compose = next(u for u in config["updates"] if u["package-ecosystem"] == "docker-compose")
    assert {"dependency-name": "postgres", "update-types": ["version-update:semver-major"]} in compose["ignore"]
