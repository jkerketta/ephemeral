"""``ephemeral init``: GitHub App manifest flow (C5), stdlib-only host side."""

from __future__ import annotations

import html
import importlib.util
import io
import json
import re
import stat
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import ModuleType

import pytest

FAKE_PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIfake\n-----END RSA PRIVATE KEY-----"
CONVERSION = {
    "id": 424242,
    "slug": "ephemeral-test",
    "client_id": "Iv23liFAKECLIENT",
    "client_secret": "cs-should-never-be-printed",
    "webhook_secret": "whsec-should-never-be-printed",
    "pem": FAKE_PEM,
    "html_url": "https://github.com/apps/ephemeral-test",
}


def _load_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        f"ephemeral_cli_init_{id(tmp_path)}", repo_root / "installer" / "ephemeral-cli.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "REPO_DIR", tmp_path)
    monkeypatch.setattr(module, "ENV_FILE", tmp_path / ".env")
    for var in ("EPHEMERAL_TUNNEL_HOST", "EPHEMERAL_WEBHOOK_HOST", "GITHUB_APP_ID"):
        monkeypatch.delenv(var, raising=False)
    return module


@pytest.fixture
def cli(tmp_path, monkeypatch):
    return _load_cli(tmp_path, monkeypatch)


# --- manifest -------------------------------------------------------------


def test_manifest_contents(cli) -> None:
    m = cli.build_manifest(
        name="ephemeral-box",
        webhook_host="hooks.example.com",
        redirect_url="http://127.0.0.1:5555/callback",
    )
    assert m["name"] == "ephemeral-box"
    assert m["url"] == "https://hooks.example.com"
    assert m["hook_attributes"] == {"url": "https://hooks.example.com/webhook", "active": True}
    assert m["redirect_url"] == "http://127.0.0.1:5555/callback"
    assert m["public"] is False
    assert m["default_events"] == ["pull_request"]
    assert m["default_permissions"] == {
        "contents": "read",
        "pull_requests": "write",
        "statuses": "write",
        "deployments": "write",
        "metadata": "read",
    }
    assert cli.build_manifest(
        name="n", webhook_host="h.example", redirect_url="r", url="https://x.example"
    )["url"] == "https://x.example"


def test_manifest_post_urls(cli) -> None:
    assert cli.manifest_post_url("abc") == "https://github.com/settings/apps/new?state=abc"
    assert (
        cli.manifest_post_url("abc", org="my org")
        == "https://github.com/organizations/my%20org/settings/apps/new?state=abc"
    )


def test_manifest_page_escapes_and_autosubmits(cli) -> None:
    manifest = {"name": "x'\"<script>", "url": "https://a.example"}
    page = cli.render_manifest_page(manifest, "https://github.com/settings/apps/new?state=s&x=1")
    assert "<script>document.getElementById('manifest').submit();</script>" in page
    assert "x'\"<script>" not in page
    value = re.search(r"name='manifest' value='([^']*)'", page).group(1)
    assert json.loads(html.unescape(value)) == manifest
    assert "action='https://github.com/settings/apps/new?state=s&amp;x=1'" in page


def test_default_app_name(cli, monkeypatch) -> None:
    monkeypatch.setattr(cli.socket, "gethostname", lambda: "My_Box.local")
    assert cli.default_app_name() == "ephemeral-my-box"
    monkeypatch.setattr(cli.socket, "gethostname", lambda: "x" * 80)
    assert len(cli.default_app_name()) <= 34


# --- state + conversion ---------------------------------------------------


def test_state_check(cli) -> None:
    assert cli.state_matches("s3", "s3")
    assert not cli.state_matches("s3", "s4")
    assert not cli.state_matches("s3", None)
    assert not cli.state_matches("s3", "")


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_conversion_posts_to_manifest_endpoint(cli) -> None:
    seen = {}

    def opener(request, timeout):
        seen["url"], seen["method"], seen["timeout"] = request.full_url, request.get_method(), timeout
        return _Resp(json.dumps(CONVERSION).encode())

    data = cli.convert_manifest_code("abc_DEF-123", opener=opener)
    assert data["id"] == 424242
    assert seen == {
        "url": "https://api.github.com/app-manifests/abc_DEF-123/conversions",
        "method": "POST",
        "timeout": 30,
    }


@pytest.mark.parametrize("code", ["", "../x", "a/b", "a b", "x" * 201])
def test_conversion_rejects_bad_codes(cli, code) -> None:
    with pytest.raises(ValueError):
        cli.convert_manifest_code(code, opener=lambda *a, **k: pytest.fail("no request"))


@pytest.mark.parametrize(
    ("behaviour", "message"),
    [
        (urllib.error.HTTPError("u", 404, "nf", {}, None), "HTTP 404"),
        (urllib.error.URLError("down"), "Could not reach GitHub"),
        (b"not json", "non-JSON"),
        (b"[1, 2]", "unexpected"),
        (json.dumps({"id": 1}).encode(), "missing pem, html_url"),
    ],
)
def test_conversion_errors(cli, behaviour, message) -> None:
    def opener(request, timeout):
        if isinstance(behaviour, Exception):
            raise behaviour
        return _Resp(behaviour)

    with pytest.raises(RuntimeError, match=message):
        cli.convert_manifest_code("code", opener=opener)


# --- .env upsert + key ----------------------------------------------------


def test_upsert_env_preserves_and_replaces(cli, tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("# comment\nTRAEFIK_DOMAIN=example.com\nGITHUB_APP_ID=1\n#GITHUB_APP_ID=old\n")
    cli.upsert_env(env, {"GITHUB_APP_ID": "2", "NEW_KEY": "v"})
    assert env.read_text() == (
        "# comment\nTRAEFIK_DOMAIN=example.com\nGITHUB_APP_ID=2\n#GITHUB_APP_ID=old\nNEW_KEY=v\n"
    )
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    fresh = tmp_path / "fresh.env"
    cli.upsert_env(fresh, {"A": "1"})
    assert fresh.read_text() == "A=1\n"


def test_apply_credentials_writes_env_and_key_without_printing(cli, tmp_path, capsys) -> None:
    env = tmp_path / ".env"
    env.write_text("TRAEFIK_DOMAIN=example.com\nGITHUB_WEBHOOK_SECRET=\n")
    facts = cli.apply_app_credentials(
        CONVERSION, repo_dir=tmp_path, env_file=env, webhook_host="hooks.example.com"
    )
    parsed = dict(line.split("=", 1) for line in env.read_text().splitlines() if "=" in line)
    key_path = tmp_path / "secrets" / "github-app.pem"
    assert parsed["GITHUB_APP_ID"] == "424242"
    assert parsed["GITHUB_WEBHOOK_SECRET"] == "whsec-should-never-be-printed"
    assert parsed["GITHUB_APP_CLIENT_ID"] == "Iv23liFAKECLIENT"
    assert parsed["GITHUB_APP_PRIVATE_KEY_PATH"] == str(key_path)
    assert parsed["EPHEMERAL_TUNNEL_HOST"] == "hooks.example.com"
    assert parsed["TRAEFIK_DOMAIN"] == "example.com"
    assert "client_secret" not in env.read_text() and "cs-should" not in env.read_text()
    assert key_path.read_text() == FAKE_PEM + "\n"
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(key_path.parent.stat().st_mode) == 0o700
    assert facts["install_url"] == "https://github.com/apps/ephemeral-test/installations/new"
    assert "never-be-printed" not in json.dumps(facts)
    assert capsys.readouterr().out == ""


def test_apply_credentials_generates_missing_secret(cli, tmp_path) -> None:
    conv = {**CONVERSION, "webhook_secret": None, "client_id": None}
    facts = cli.apply_app_credentials(conv, repo_dir=tmp_path, env_file=tmp_path / ".env")
    text = (tmp_path / ".env").read_text()
    secret = re.search(r"GITHUB_WEBHOOK_SECRET=([0-9a-f]+)", text).group(1)
    assert len(secret) == 64 and facts["generated_secret"] == "yes"
    assert "GITHUB_APP_CLIENT_ID" not in text and "EPHEMERAL_TUNNEL_HOST" not in text


def test_secrets_dir_is_gitignored() -> None:
    gitignore = Path(__file__).resolve().parents[2] / ".gitignore"
    assert "secrets/" in gitignore.read_text().splitlines()


# --- local server flow ----------------------------------------------------


def _drive(cli, actions, *, converter=None, timeout=10):
    """Run the manifest flow with a fake browser that performs ``actions``."""
    responses: list[tuple[int, str]] = []
    converter = converter or (lambda code: {**CONVERSION, "_code": code})

    def fake_browser(url: str) -> bool:
        def worker() -> None:
            for action in actions:
                target = action(url, state_box[0]) if callable(action) else url + action
                try:
                    with urllib.request.urlopen(target, timeout=5) as r:
                        responses.append((r.status, r.read().decode()))
                except urllib.error.HTTPError as exc:
                    responses.append((exc.code, exc.read().decode()))

        threading.Thread(target=worker, daemon=True).start()
        return True

    state_box: list[str] = [""]
    real_render = cli.render_manifest_page

    def capture_state(manifest, action_url):
        state_box[0] = re.search(r"state=([^&]+)", action_url).group(1)
        return real_render(manifest, action_url)

    cli.render_manifest_page = capture_state
    try:
        result = cli.run_manifest_flow(
            lambda redirect: cli.build_manifest(
                name="n", webhook_host="h.example.com", redirect_url=redirect
            ),
            open_browser=fake_browser,
            converter=converter,
            timeout=timeout,
        )
    finally:
        cli.render_manifest_page = real_render
    return result, responses


def test_flow_serves_page_rejects_bad_state_then_converts(cli) -> None:
    import urllib.parse

    actions = [
        "",
        "nope",
        "callback?code=abc&state=wrong",
        lambda url, state: f"{url}callback?code=thecode&state={urllib.parse.quote(state)}",
    ]
    result, responses = _drive(cli, actions)
    assert result["_code"] == "thecode"
    statuses = [s for s, _ in responses]
    assert statuses[:3] == [200, 404, 400]
    assert "name='manifest'" in responses[0][1]
    assert "127.0.0.1" in responses[0][1]  # redirect_url embedded in the manifest


def test_flow_conversion_error(cli) -> None:
    def converter(code):
        raise RuntimeError("GitHub rejected the manifest code (HTTP 404)")

    with pytest.raises(RuntimeError, match="HTTP 404"):
        _drive(cli, [lambda url, s: f"{url}callback?code=c&state={s}"], converter=converter)


def test_flow_times_out(cli, capsys) -> None:
    with pytest.raises(TimeoutError):
        cli.run_manifest_flow(
            lambda r: {"redirect_url": r},
            open_browser=None,
            converter=lambda c: {},
            timeout=0.3,
        )
    assert "Open this URL" in capsys.readouterr().out


# --- cmd_init -------------------------------------------------------------


def test_cmd_init_end_to_end_without_leaking_secrets(cli, tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / ".env").write_text("GITHUB_APP_ID=1\n")
    captured = {}

    def fake_flow(manifest_for, *, org, open_browser, **_kw):
        captured["manifest"] = manifest_for("http://127.0.0.1:1/callback")
        captured["org"] = org
        return dict(CONVERSION)

    monkeypatch.setattr(cli, "run_manifest_flow", fake_flow)
    assert cli.main(["init", "--webhook-host", "hooks.example.com", "--org", "acme", "--name", "eph"]) == 0
    out = capsys.readouterr().out
    assert captured["org"] == "acme" and captured["manifest"]["name"] == "eph"
    assert captured["manifest"]["hook_attributes"]["url"] == "https://hooks.example.com/webhook"
    assert "https://github.com/apps/ephemeral-test/installations/new" in out
    assert "never-be-printed" not in out and "MIIfake" not in out
    assert "GITHUB_APP_ID=424242" in (tmp_path / ".env").read_text()


def test_cmd_init_uses_env_tunnel_host(cli, tmp_path, monkeypatch, capsys) -> None:
    (tmp_path / ".env").write_text("EPHEMERAL_TUNNEL_HOST=from-env.example.com\n")
    seen = {}

    def fake_flow(manifest_for, *, org, open_browser, **_kw):
        seen["m"] = manifest_for("r")
        return dict(CONVERSION, webhook_secret="")

    monkeypatch.setattr(cli, "run_manifest_flow", fake_flow)
    assert cli.main(["init", "--no-browser"]) == 0
    assert seen["m"]["hook_attributes"]["url"] == "https://from-env.example.com/webhook"
    assert "was generated" in capsys.readouterr().out


@pytest.mark.parametrize("host", [None, "https://x.example", "bad`host", "a b"])
def test_cmd_init_rejects_missing_or_bad_host(cli, monkeypatch, host) -> None:
    monkeypatch.setattr(cli, "run_manifest_flow", lambda *a, **k: pytest.fail("no flow"))
    argv = ["init"] + (["--webhook-host", host] if host else [])
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 1


def test_cmd_init_flow_failure(cli, monkeypatch) -> None:
    def boom(*a, **k):
        raise TimeoutError("timed out waiting for the GitHub App callback")

    monkeypatch.setattr(cli, "run_manifest_flow", boom)
    with pytest.raises(SystemExit) as exc:
        cli.main(["init", "--webhook-host", "h.example.com"])
    assert exc.value.code == 1
