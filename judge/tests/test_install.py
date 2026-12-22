"""Tests for judge/install.sh.

Every run uses a temp HERMES_HOME, a temp review dir, a temp site.env, a temp unit dir and HOME pointed at a
temp dir, so the real ~/.hermes is never read for config or written. The only thing borrowed from the real
machine is the Hermes venv's Python interpreter (for PyYAML); it is executed, never modified.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

JUDGE = Path(__file__).resolve().parents[1]
INSTALL = JUDGE / "install.sh"


def _find_venv_python() -> str | None:
    cands = [os.environ.get("HERMES_VENV_PYTHON"), str(Path.home() / ".hermes/hermes-agent/venv/bin/python")]
    for c in cands:
        if c and os.access(c, os.X_OK):
            ok = subprocess.run([c, "-c", "import yaml"], capture_output=True).returncode == 0
            if ok:
                return c
    return None


VENV_PY = _find_venv_python()
pytestmark = pytest.mark.skipif(
    VENV_PY is None,
    reason="Hermes venv Python with PyYAML not found (set HERMES_VENV_PYTHON or install Hermes); "
           "install.sh edits config.yaml with it",
)

SAMPLE_CONFIG = """\
# Hermes profile config (synthetic test fixture)
model:
  default: coder        # local alias
  provider: custom
agent:
  max_turns: 90
  max_verify_nudges: 2

# Shell hooks the user added by hand.
hooks:
  # block rm -rf
  pre_tool_call:
    - matcher: "terminal"
      command: "~/.hermes/agent-hooks/block-rm-rf.sh"
      timeout: 5
  post_tool_call:
    - matcher: "write_file"
      command: "~/.hermes/agent-hooks/auto-format.sh"
  outbound:
    - url: "https://ci.example.com/hermes"
      events: ["on_session_end"]

# Consent: leave this false.
hooks_auto_accept: false
security:
  redact_secrets: true   # keep
command_allowlist:
  - "git status"
"""

SAMPLE_NO_HOOKS = """\
# minimal profile
model:
  default: coder
hooks_auto_accept: false
"""

FAKE_PLUGINS = """\
from typing import Set
VALID_HOOKS: Set[str] = {
    "pre_tool_call", "post_tool_call", "pre_llm_call", "post_llm_call",
    # comment inside the set
    "pre_verify", "on_session_start", "on_session_end", "transform_api_error_classification",
}
SHELL_UNSUPPORTED_HOOKS: Set[str] = {"transform_api_error_classification"}
"""

POLICY_TMPL = '{"version": 1, "hosts": {"domain": "${SPARK_DOMAIN}", "edge_user": "${EDGE_SSH_USER}"}}\n'


def _yaml(text: str):
    out = subprocess.run([VENV_PY, "-c", "import sys, json, yaml; print(json.dumps(yaml.safe_load(sys.stdin.read())))"],
                         input=text, capture_output=True, text=True, check=True).stdout
    import json
    return json.loads(out)


@pytest.fixture
def env(tmp_path):
    """A throwaway judge checkout, Hermes home, hermes source stub, site.env and HOME."""
    judge = tmp_path / "repo" / "judge"
    (judge / "hooks").mkdir(parents=True)
    shutil.copy2(INSTALL, judge / "install.sh")
    if (JUDGE / "lib").is_dir():          # exercise the shared site.env loader when it exists
        shutil.copytree(JUDGE / "lib", judge / "lib", ignore=shutil.ignore_patterns("__pycache__"))
    for h in ("gate", "verify", "enqueue", "inject"):
        (judge / "hooks" / f"{h}.py").write_text("import sys; sys.stdin.read(); print('{}')\n")
    (judge / "policy").mkdir()
    (judge / "policy" / "gate-policy.json.tmpl").write_text(POLICY_TMPL)

    home = tmp_path / "home"
    home.mkdir()
    hermes = tmp_path / "hermes-home"
    hermes.mkdir()
    (hermes / "config.yaml").write_text(SAMPLE_CONFIG)
    src = tmp_path / "hermes-src"
    (src / "hermes_cli").mkdir(parents=True)
    (src / "hermes_cli" / "plugins.py").write_text(FAKE_PLUGINS)
    site = tmp_path / "repo" / "site.env"
    site.write_text("SPARK_DOMAIN=example.com\nEDGE_SSH_USER=ubuntu\nJUDGE_MODE=frontier\n")

    class E:
        pass
    e = E()
    e.tmp, e.judge, e.home, e.hermes, e.src, e.site = tmp_path, judge, home, hermes, src, site
    e.config = hermes / "config.yaml"
    e.review = tmp_path / "review"
    e.units = tmp_path / "units"

    def run(*args, check=True, site_arg=True, extra_env=None):
        clean = {k: v for k, v in os.environ.items()
                 if k not in ("HERMES_HOME", "JUDGE_REVIEW_DIR", "JUDGE_SITE_ENV", "SITE_ENV", "XDG_CONFIG_HOME")
                 and not k.startswith(("JUDGE_", "SPARK_", "EDGE_", "BACKEND_"))}
        clean["HOME"] = str(home)
        clean.update(extra_env or {})
        cmd = ["bash", str(judge / "install.sh"), "--hermes-home", str(hermes), "--hermes-python", VENV_PY,
               "--hermes-src", str(src), *(["--site-env", str(site)] if site_arg else []),
               "--review-dir", str(e.review), "--unit-dir", str(e.units), *args]
        p = subprocess.run(cmd, capture_output=True, text=True, env=clean, timeout=60)
        if check and p.returncode != 0:
            raise AssertionError(f"install.sh {args} failed rc={p.returncode}\n{p.stdout}\n{p.stderr}")
        return p
    e.run = run
    e.backups = lambda: sorted(hermes.glob("config.yaml.bak-judge-*"))
    return e


def _managed(entries):
    return [x for x in entries or [] if x.get("managed_by") == "agent-judge"]


def test_bash_syntax():
    assert subprocess.run(["bash", "-n", str(INSTALL)]).returncode == 0


def test_dry_run_changes_nothing(env):
    before = env.config.read_bytes()
    p = env.run()                       # default mode is dry-run
    assert "dry run" in p.stdout.lower()
    assert "gate.py" in p.stdout and "fail_closed: true" in p.stdout
    assert "Diff of config.yaml" in p.stdout
    assert env.config.read_bytes() == before
    assert env.backups() == []
    assert not env.review.exists()
    assert sorted(x.name for x in env.hermes.iterdir()) == ["config.yaml"]


def test_apply_merges_and_preserves(env):
    original = _yaml(SAMPLE_CONFIG)
    env.run("--apply")
    text = env.config.read_text()
    data = _yaml(text)

    # Everything outside hooks: is untouched, comments outside the block included.
    for k, v in original.items():
        if k != "hooks":
            assert data[k] == v
    assert "# Hermes profile config (synthetic test fixture)" in text
    assert "default: coder        # local alias" in text
    assert "# Consent: leave this false." in text
    assert "redact_secrets: true   # keep" in text
    assert data["hooks_auto_accept"] is False
    assert "hooks_auto_accept: true" not in text

    hooks = data["hooks"]
    # The user's own entries are kept, first, unchanged.
    assert hooks["pre_tool_call"][0] == original["hooks"]["pre_tool_call"][0]
    assert hooks["post_tool_call"][0] == original["hooks"]["post_tool_call"][0]
    assert hooks["outbound"] == original["hooks"]["outbound"]

    gate = _managed(hooks["pre_tool_call"])
    assert len(gate) == 1
    assert gate[0]["matcher"] == "terminal|write_file|patch|read_file"
    assert gate[0]["command"].endswith(str(env.judge / "hooks" / "gate.py"))
    assert gate[0]["timeout"] == 10 and gate[0]["fail_closed"] is True
    post = _managed(hooks["post_tool_call"])
    assert len(post) == 1 and post[0]["matcher"] == "write_file|patch|terminal|memory|skill_manage|read_file" and post[0]["command"].endswith("enqueue.py")
    for ev in ("on_session_start", "on_session_end"):
        assert len(hooks[ev]) == 1 and hooks[ev][0]["command"].endswith("hooks/enqueue.py")
    assert hooks["pre_verify"][0]["command"].endswith("hooks/verify.py") and hooks["pre_verify"][0]["timeout"] == 60
    assert hooks["pre_llm_call"][0]["command"].endswith("hooks/inject.py") and hooks["pre_llm_call"][0]["timeout"] == 10
    for ev, entries in hooks.items():
        if ev == "outbound":
            continue
        for x in _managed(entries):
            assert "fail_closed" not in x or ev == "pre_tool_call"

    # Backup of the original, review dir 700, policy rendered 600.
    backups = env.backups()
    assert len(backups) == 1 and backups[0].read_text() == SAMPLE_CONFIG
    assert stat.S_IMODE(env.review.stat().st_mode) == 0o700
    for d in ("queue", "evidence", "findings", "acks", "done", "snapshots"):
        assert stat.S_IMODE((env.review / d).stat().st_mode) == 0o700
    pol = env.review / "gate-policy.json"
    assert stat.S_IMODE(pol.stat().st_mode) == 0o600
    import json
    assert json.loads(pol.read_text())["hosts"] == {"domain": "example.com", "edge_user": "ubuntu"}


def test_reapply_is_idempotent(env):
    env.run("--apply")
    first = env.config.read_bytes()
    p = env.run("--apply")
    assert "no change needed" in p.stdout
    assert env.config.read_bytes() == first
    assert len(env.backups()) == 1
    hooks = _yaml(first.decode())["hooks"]
    assert all(len(_managed(v)) <= 1 for k, v in hooks.items() if k != "outbound")


def test_consent_step_printed_and_auto_accept_untouched(env):
    p = env.run("--apply")
    assert "consent" in p.stdout.lower()
    assert "hooks list" in p.stdout and "hooks doctor" in p.stdout
    assert _yaml(env.config.read_text())["hooks_auto_accept"] is False


def test_uninstall_removes_only_managed(env):
    env.run("--apply")
    env.review.joinpath("findings", "keep.json").write_text("{}")
    p = env.run("--uninstall")
    data = _yaml(env.config.read_text())
    assert data == _yaml(SAMPLE_CONFIG)           # back to exactly the user's entries
    assert (env.review / "findings" / "keep.json").exists()   # review data is left alone
    assert "hooks revoke" in p.stdout
    assert len(env.backups()) == 2


def test_uninstall_dry_run_changes_nothing(env):
    env.run("--apply")
    before = env.config.read_bytes()
    env.run("--uninstall", "--dry-run")
    assert env.config.read_bytes() == before


def test_install_into_config_without_hooks_then_uninstall(env):
    env.config.write_text(SAMPLE_NO_HOOKS)
    env.run("--apply")
    text = env.config.read_text()
    assert text.startswith(SAMPLE_NO_HOOKS)       # appended, original text intact
    assert len(_yaml(text)["hooks"]) == 6
    env.run("--uninstall")
    assert _yaml(env.config.read_text()) == _yaml(SAMPLE_NO_HOOKS)
    assert "hooks:" not in env.config.read_text()


def test_untagged_entry_from_old_checkout_is_replaced_not_duplicated(env):
    # An entry whose tag was lost but whose command points at a judge hook is still managed.
    old = SAMPLE_CONFIG.replace(
        '      timeout: 5\n',
        '      timeout: 5\n    - matcher: "terminal"\n      command: "/usr/bin/python3 /opt/old/judge/hooks/gate.py"\n', 1)
    env.config.write_text(old)
    env.run("--apply")
    pre = _yaml(env.config.read_text())["hooks"]["pre_tool_call"]
    assert [x["command"] for x in pre if "gate.py" in x["command"]] == [
        x["command"] for x in _managed(pre)]
    assert len(pre) == 2 and pre[0]["command"] == "~/.hermes/agent-hooks/block-rm-rf.sh"


def test_inline_loader_without_shared_lib(env):
    shutil.rmtree(env.judge / "lib", ignore_errors=True)
    env.site.write_text('SPARK_DOMAIN="example.org"   # quoted\nEDGE_SSH_USER=admin # trailing\n')
    env.run("--apply")
    import json
    assert json.loads((env.review / "gate-policy.json").read_text())["hosts"] == {
        "domain": "example.org", "edge_user": "admin"}


def test_apply_refuses_when_hook_scripts_missing(env):
    (env.judge / "hooks" / "gate.py").unlink()
    before = env.config.read_bytes()
    p = env.run("--apply", check=False)
    assert p.returncode != 0 and "gate.py" in p.stderr
    assert env.config.read_bytes() == before


def test_unsupported_event_is_skipped(env):
    (env.src / "hermes_cli" / "plugins.py").write_text(FAKE_PLUGINS.replace('"pre_verify", ', ""))
    p = env.run("--apply")
    assert "pre_verify" in p.stdout and "WARNING" in p.stdout
    assert "pre_verify" not in _yaml(env.config.read_text())["hooks"]


def test_with_units_installs_files_and_only_prints_systemctl(env):
    (env.judge / "runner" / "units").mkdir(parents=True)
    (env.judge / "runner" / "units" / "judge-runner.path").write_text("[Path]\nPathChanged=${JUDGE_REVIEW_DIR}/queue\n")
    (env.judge / "runner" / "units" / "judge-runner.service.tmpl").write_text(
        "[Service]\nExecStart=${JUDGE_PYTHON} ${JUDGE_DIR}/runner/run.py\nEnvironment=X=${NOT_A_SITE_VAR}\n")
    (env.judge / "watch").mkdir()
    (env.judge / "watch" / "judge-watch.service").write_text("[Service]\nExecStart=/bin/true\n")
    p = env.run("--apply", "--with-units")
    svc = (env.units / "judge-runner.service").read_text()
    assert str(env.judge) in svc and "${NOT_A_SITE_VAR}" in svc
    assert (env.units / "judge-runner.path").read_text() == f"[Path]\nPathChanged={env.review}/queue\n"
    assert (env.units / "judge-watch.service").exists()
    assert "systemctl --user enable --now judge-runner.path judge-watch.service" in p.stdout
    p = env.run("--uninstall", "--with-units")
    assert not any(env.units.iterdir())
    assert "systemctl --user disable --now" in p.stdout


def test_real_units_render_completely(env):
    """The shipped units: every ${...} is rendered, both services use the installer's interpreter, the
    review service finds `claude` in ~/.local/bin and never inherits a gateway endpoint."""
    for sub, names in (("runner/units", ("judge-review.service", "judge-review.path")),
                       ("watch", ("judge-runaway-watch.service",))):
        (env.judge / sub).mkdir(parents=True, exist_ok=True)
        for n in names:
            shutil.copy2(JUDGE / sub / n, env.judge / sub / n)
    py = env.tmp / "bin" / "python3"            # not /usr/bin/python3: catches a hardcoded interpreter
    py.parent.mkdir()
    py.symlink_to(sys.executable)
    p = env.run("--apply", "--with-units", "--python", str(py))
    assert "systemctl --user enable --now judge-review.path judge-runaway-watch.service" in p.stdout
    rendered = {n: (env.units / n).read_text() for n in
                ("judge-review.service", "judge-review.path", "judge-runaway-watch.service")}
    for n, text in rendered.items():
        body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        assert "${" not in body, f"{n} has an unrendered variable"
    svc = rendered["judge-review.service"]
    assert f"ExecStart={py} {env.judge}/runner/run_judge.py --pending" in svc
    assert "Environment=PATH=%h/.local/bin:" in svc
    assert "UnsetEnvironment=ANTHROPIC_BASE_URL" in svc
    assert f"Environment=JUDGE_REVIEW_DIR={env.review}" in svc
    assert f"PathChanged={env.review}/queue" in rendered["judge-review.path"]
    assert f"ExecStart={py} {env.judge}/watch/runaway.py" in rendered["judge-runaway-watch.service"]


# ---------------------------------------------------------------- #40/#41 units: limits, timer, alerts
def _ship_all_units(env):
    for sub in ("runner/units", "watch"):
        (env.judge / sub).mkdir(parents=True, exist_ok=True)
        for f in sorted((JUDGE / sub).iterdir()):
            if f.suffix in (".service", ".path", ".timer"):
                shutil.copy2(f, env.judge / sub / f.name)


PROFILE_TEMPLATES = ("judge-review@.service", "judge-review@.path", "judge-review@.timer")
SHIPPED = ("judge-review.service", "judge-review.path", "judge-review.timer", "judge-alert@.service",
           "judge-runaway-watch.service", *PROFILE_TEMPLATES)


def test_units_have_limits_timer_and_alerts(env):
    _ship_all_units(env)
    p = env.run("--apply", "--with-units")
    assert sorted(x.name for x in env.units.iterdir()) == sorted(SHIPPED)
    u = {n: (env.units / n).read_text() for n in SHIPPED}
    for n, text in u.items():
        body = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        assert "${" not in body, f"{n} has an unrendered variable"
    svc = u["judge-review.service"]
    unit_sec = svc.split("[Service]")[0]
    assert "StartLimitIntervalSec=0" in unit_sec and "OnFailure=judge-alert@%n.service" in unit_sec
    path = u["judge-review.path"]
    assert "TriggerLimitIntervalSec=2s" in path and "TriggerLimitBurst=1000" in path
    assert "OnFailure=judge-alert@%n.service" in path.split("[Path]")[0]
    assert f"PathChanged={env.review}/queue\n" in path
    timer = u["judge-review.timer"]
    assert "Unit=judge-review.service" in timer and "OnUnitInactiveSec=5min" in timer and "OnActiveSec=" in timer
    assert "WantedBy=timers.target" in timer
    alert = u["judge-alert@.service"]
    assert f"/runner/alert.py %i" in alert and f"Environment=JUDGE_REVIEW_DIR={env.review}" in alert
    assert "[Install]" not in alert
    # enabled: path, timer and watcher; never the template, never the triggered service
    assert ("systemctl --user enable --now judge-review.path judge-review.timer judge-runaway-watch.service"
            in p.stdout)
    assert "systemctl --user reset-failed judge-review.service judge-review.path judge-review.timer judge-runaway-watch.service" in p.stdout
    assert "systemctl --user restart judge-review.path judge-review.timer" in p.stdout
    assert "judge-alert@" not in "".join(ln for ln in p.stdout.splitlines() if "enable --now" in ln)
    assert (env.review / "queue" / "deferred").is_dir()
    p = env.run("--uninstall", "--with-units")
    assert not any(env.units.iterdir())
    assert "disable --now judge-review.path judge-review.timer judge-runaway-watch.service" in p.stdout


def test_start_runs_reset_failed_enable_and_restart(env, monkeypatch):
    """--start drives systemctl (a stub here: the live user manager is never touched)."""
    _ship_all_units(env)
    stub = env.tmp / "stub"
    stub.mkdir()
    log = env.tmp / "systemctl.log"
    (stub / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
    (stub / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub}:{os.environ['PATH']}")
    env.run("--apply", "--with-units", "--start")
    calls = log.read_text().splitlines()
    assert calls[0] == "--user daemon-reload"
    assert calls[1] == "--user reset-failed judge-review.service judge-review.path judge-review.timer judge-runaway-watch.service"
    assert calls[2] == "--user enable --now judge-review.path judge-review.timer judge-runaway-watch.service"
    assert calls[3] == "--user restart judge-review.path judge-review.timer"


@pytest.mark.skipif(not shutil.which("systemd-analyze"), reason="systemd-analyze not installed")
def test_rendered_units_pass_systemd_analyze_verify(env):
    """The real systemd parser on the rendered files (temp dir only; `verify` loads them into a private
    manager, it does not touch the running user units). Any warning (unknown key, bad value) fails."""
    _ship_all_units(env)
    env.run("--apply", "--with-units", "--python", sys.executable)
    names = [n for n in SHIPPED if "@." not in n] + ["judge-alert@judge-review.service.service"]
    # the per-profile templates as instances (also a name with - and .), and the alert unit their OnFailure= starts
    names += [n.replace("@.", f"@{prof}.") for n in PROFILE_TEMPLATES for prof in ("alpha", "my-prof.2")]
    names += ["judge-alert@judge-review@alpha.service.service"]
    p = subprocess.run(["systemd-analyze", "--user", "verify", *names], cwd=env.units, capture_output=True,
                       text=True, timeout=60)
    out = (p.stdout + p.stderr).strip()
    assert p.returncode == 0 and out == "", out


# ---------------------------------------------------------------- 0a: judge.env merge (temp HOME only)
def _judge_env(env):
    return env.home / ".config" / "judge" / "judge.env"


def test_apply_creates_judge_env_with_site_env_only(env):
    p = env.run("--apply")
    je = _judge_env(env)
    assert je.is_file() and stat.S_IMODE(je.stat().st_mode) == 0o600
    keys = [l.split("=", 1)[0] for l in je.read_text().splitlines() if l and not l.startswith("#")]
    assert keys == ["SITE_ENV"]
    assert f"SITE_ENV={env.site}" in je.read_text().splitlines()
    assert "judge.env: created" in p.stdout


def test_dry_run_does_not_write_judge_env(env):
    p = env.run()
    assert not _judge_env(env).exists()
    assert "judge.env: would create" in p.stdout


def test_judge_env_merge_keeps_knobs_and_is_idempotent(env):
    je = _judge_env(env)
    je.parent.mkdir(parents=True)
    je.write_text("# mine\nJUDGE_MODE=local\nSITE_ENV=/old/site.env\nJUDGE_FRONTIER_DAILY_MAX=5\n")
    env.run("--apply")
    text = je.read_text()
    assert text == f"# mine\nJUDGE_MODE=local\nSITE_ENV={env.site}\nJUDGE_FRONTIER_DAILY_MAX=5\n"
    backups = sorted(je.parent.glob("judge.env.bak-judge-*"))
    assert len(backups) == 1 and "SITE_ENV=/old/site.env" in backups[0].read_text()
    p = env.run("--apply")              # second run: nothing changes, no new backup
    assert je.read_text() == text and "judge.env: no change needed" in p.stdout
    assert sorted(je.parent.glob("judge.env.bak-judge-*")) == backups
    # a run without --site-env resolves SITE_ENV from judge.env itself and keeps it
    env.run("--apply", site_arg=False)
    assert je.read_text() == text


def test_judge_env_merge_honours_judge_env_override(env):
    je = env.tmp / "elsewhere" / "judge.env"
    env.run("--apply", extra_env={"JUDGE_ENV": str(je)})
    assert f"SITE_ENV={env.site}" in je.read_text().splitlines()
    assert not _judge_env(env).exists()


def test_judge_env_identifying_keys_warned_not_moved(env):
    je = _judge_env(env)
    je.parent.mkdir(parents=True)
    je.write_text("JUDGE_SSH_ALIASES=edge-example\n")
    p = env.run("--apply")
    assert "JUDGE_SSH_ALIASES: site-identifying keys belong in site.env" in p.stderr
    assert je.read_text().splitlines() == ["JUDGE_SSH_ALIASES=edge-example", f"SITE_ENV={env.site}"]


def test_no_repo_root_site_env_search(env):
    """0a: <judge>/../site.env exists (the fixture's), but without --site-env, $SITE_ENV, judge.env or
    ~/.config/deck/site.env nothing is resolved: no SITE_ENV= is written and the operator is warned."""
    assert (env.judge.parent / "site.env").is_file()
    p = env.run("--apply", site_arg=False, check=False)  # the gate policy then cannot render: rc != 0
    assert p.returncode != 0
    assert "no site env resolved" in p.stderr
    assert str(env.judge.parent / "site.env") not in p.stdout
    assert not _judge_env(env).exists()


def test_deck_site_env_is_the_default(env):
    deck = env.home / ".config" / "deck"
    deck.mkdir(parents=True)
    (deck / "site.env").symlink_to(env.site)
    env.run("--apply", site_arg=False)
    assert f"SITE_ENV={deck / 'site.env'}" in _judge_env(env).read_text().splitlines()  # the link, not its target


def test_inline_site_env_lookup_without_shared_lib(env):
    """Without lib/config.py the installer still follows the 0a order (judge.env, then ~/.config/deck/site.env)."""
    shutil.rmtree(env.judge / "lib", ignore_errors=True)
    je = _judge_env(env)
    je.parent.mkdir(parents=True)
    je.write_text(f"JUDGE_MODE=frontier\nSITE_ENV='{env.site}'\n")
    p = env.run("--apply", site_arg=False)
    assert f"site.env      {env.site}" in p.stdout
    assert je.read_text().splitlines() == ["JUDGE_MODE=frontier", f"SITE_ENV={env.site}"]


# ---------------------------------------------------------------- per-profile runner units (--profile)
def _profile(env, name, hooks=True, queue=False):
    d = env.hermes / "profiles" / name
    d.mkdir(parents=True)
    (d / "config.yaml").write_text("hooks:\n  post_tool_call:\n  - command: python3 /x/judge/hooks/enqueue.py\n"
                                   if hooks else "model: {}\n")
    if queue:
        (d / "review" / "queue").mkdir(parents=True)
    return d


def _stub_systemctl(env, monkeypatch):
    stub = env.tmp / "stub"
    stub.mkdir()
    log = env.tmp / "systemctl.log"
    (stub / "systemctl").write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
    (stub / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub}:{os.environ['PATH']}")
    return log


def test_profile_dry_run_prints_plan_and_changes_nothing(env):
    _ship_all_units(env)
    prof = _profile(env, "alpha")
    before = env.config.read_text()
    p = env.run("--profile", "alpha")
    assert "profile runner units (dry-run)" in p.stdout
    for t in PROFILE_TEMPLATES:
        assert f"units: would install {env.judge}/runner/units/{t} -> {env.units}/{t}" in p.stdout
    assert f"profile alpha: would serve {prof}/review with judge-review@alpha.path judge-review@alpha.timer" in p.stdout
    assert "systemctl --user enable --now judge-review@alpha.path judge-review@alpha.timer" in p.stdout
    assert "Dry run: nothing changed" in p.stdout
    assert not env.units.exists() and not (prof / "review").exists()
    assert env.config.read_text() == before and env.backups() == []


def test_profile_apply_renders_templates_for_the_profile_dir(env):
    _ship_all_units(env)
    prof = _profile(env, "alpha")
    py = env.tmp / "bin" / "python3"
    py.parent.mkdir()
    py.symlink_to(sys.executable)
    p = env.run("--profile", "alpha", "--apply", "--python", str(py))
    # only the templates and the alert template they need: the default units are not touched by --profile
    assert sorted(x.name for x in env.units.iterdir()) == sorted((*PROFILE_TEMPLATES, "judge-alert@.service"))
    svc = (env.units / "judge-review@.service").read_text()
    body = "\n".join(ln for ln in svc.splitlines() if not ln.lstrip().startswith("#"))
    assert "${" not in body
    # instance name -> directory: HERMES_HOME and the review dir are the profile's, set on the command line
    assert (f"ExecStart=/usr/bin/env HERMES_HOME={env.hermes}/profiles/%i "
            f"JUDGE_REVIEW_DIR={env.hermes}/profiles/%i/review {py} {env.judge}/runner/run_judge.py --pending") in body
    assert f"Environment=JUDGE_USAGE_DIR={env.review}" in body          # one frontier budget: the default home's
    assert "StartLimitIntervalSec=0" in body and "OnFailure=judge-alert@%n.service" in body
    assert "UnsetEnvironment=ANTHROPIC_BASE_URL" in body and "[Install]" not in body
    path = (env.units / "judge-review@.path").read_text()
    assert f"PathChanged={env.hermes}/profiles/%i/review/queue\n" in path and "Unit=judge-review@%i.service" in path
    assert "TriggerLimitBurst=1000" in path and "OnFailure=judge-alert@%n.service" in path
    timer = (env.units / "judge-review@.timer").read_text()
    assert "Unit=judge-review@%i.service" in timer and "OnUnitInactiveSec=5min" in timer
    assert f"Environment=JUDGE_REVIEW_DIR={env.review}" in (env.units / "judge-alert@.service").read_text()
    for d in ("queue", "queue/deferred", "evidence", "findings", "acks", "done", "snapshots"):
        assert (prof / "review" / d).is_dir()
    assert stat.S_IMODE((prof / "review").stat().st_mode) == 0o700
    assert "systemctl --user enable --now judge-review@alpha.path judge-review@alpha.timer" in p.stdout
    assert env.backups() == []                                       # no config.yaml is edited
    again = env.run("--profile", "alpha", "--apply", "--python", str(py))  # idempotent
    assert (env.units / "judge-review@.service").read_text() == svc and again.returncode == 0


def test_profile_keeps_an_installed_alert_template(env):
    _ship_all_units(env)
    _profile(env, "alpha")
    env.units.mkdir()
    (env.units / "judge-alert@.service").write_text("# rendered earlier\n")
    env.run("--profile", "alpha", "--apply")
    assert (env.units / "judge-alert@.service").read_text() == "# rendered earlier\n"


def test_all_profiles_start_drives_systemctl_per_instance(env, monkeypatch):
    _ship_all_units(env)
    _profile(env, "alpha")
    _profile(env, "beta", hooks=False)
    (env.hermes / "profiles" / "not-a-profile").mkdir()               # no config.yaml: not a profile
    log = _stub_systemctl(env, monkeypatch)
    p = env.run("--all-profiles", "--apply", "--start")
    inst = "judge-review@alpha.path judge-review@alpha.timer judge-review@beta.path judge-review@beta.timer"
    assert log.read_text().splitlines() == [
        "--user daemon-reload",
        f"--user reset-failed judge-review@alpha.service judge-review@beta.service {inst}",
        f"--user enable --now {inst}",
        f"--user restart {inst}",
    ]
    assert "profile 'beta' has no judge hooks" in p.stderr and "profile 'alpha' has no judge hooks" not in p.stderr
    assert "not-a-profile" not in p.stdout


def test_profile_rejects_unknown_and_unsafe_names(env):
    _ship_all_units(env)
    _profile(env, "alpha")
    p = env.run("--profile", "ghost", "--apply", check=False)
    assert p.returncode != 0 and "no such Hermes profile: ghost" in p.stderr
    for bad in ("../alpha", "a b", "-x", ""):
        p = env.run("--profile", bad, "--apply", check=False)
        assert p.returncode != 0, bad
    assert not env.units.exists()
    (env.hermes / "profiles" / "alpha" / "config.yaml").unlink()
    (env.hermes / "profiles" / "alpha").rmdir()
    p = env.run("--all-profiles", check=False)
    assert p.returncode != 0 and "no Hermes profile found" in p.stderr


def test_profile_uninstall_disables_only_the_instances(env, monkeypatch):
    _ship_all_units(env)
    _profile(env, "alpha")
    env.run("--profile", "alpha", "--apply")
    p = env.run("--uninstall", "--profile", "alpha")
    assert "systemctl --user disable --now judge-review@alpha.path judge-review@alpha.timer" in p.stdout
    assert (env.units / "judge-review@.service").exists()             # templates stay: other profiles use them
    log = _stub_systemctl(env, monkeypatch)
    env.run("--uninstall", "--profile", "alpha", "--start")
    assert log.read_text().splitlines() == ["--user disable --now judge-review@alpha.path judge-review@alpha.timer"]
    assert (env.hermes / "profiles" / "alpha" / "review").is_dir()    # review data is kept


def test_full_uninstall_also_disables_profile_instances(env):
    _ship_all_units(env)
    env.run("--apply", "--with-units")
    wants = env.units / "default.target.wants"
    wants.mkdir()
    (wants / "judge-review@alpha.path").symlink_to(env.units / "judge-review@.path")   # as `systemctl enable` does
    (env.units / "timers.target.wants").mkdir()
    (env.units / "timers.target.wants" / "judge-review@alpha.timer").symlink_to(env.units / "judge-review@.timer")
    p = env.run("--uninstall", "--with-units")
    line = next(ln for ln in p.stdout.splitlines() if "disable --now" in ln)
    assert "judge-review.path" in line and "judge-review@alpha.path" in line and "judge-review@alpha.timer" in line
    assert not (env.units / "judge-review@.service").exists()


def test_default_install_warns_about_an_unserved_profile(env):
    """A profile whose hooks enqueue (it has review/queue) and that no enabled instance serves is named."""
    _ship_all_units(env)
    _profile(env, "alpha", queue=True)
    _profile(env, "beta", queue=True)
    _profile(env, "idle")                                             # never queued anything: not reported
    p = env.run("--apply", "--with-units")
    assert "Hermes profile 'alpha' queues review requests" in p.stderr and "--profile alpha --apply --start" in p.stderr
    assert "Hermes profile 'beta'" in p.stderr and "'idle'" not in p.stderr
    wants = env.units / "default.target.wants"
    wants.mkdir()
    (wants / "judge-review@alpha.path").symlink_to(env.units / "judge-review@.path")
    p = env.run("--apply", "--with-units")
    assert "Hermes profile 'alpha'" not in p.stderr and "Hermes profile 'beta'" in p.stderr
    p = env.run("--profile", "beta")                                 # setting up beta: nothing left unserved
    assert "queues review requests" not in p.stderr
    p = env.run("--apply")                                           # units are installed here: still checked
    assert "Hermes profile 'beta'" in p.stderr


def test_with_units_refuses_a_profile_home(env):
    """--hermes-home <root>/profiles/NAME --with-units would render the DEFAULT units for that profile."""
    _ship_all_units(env)
    prof = _profile(env, "alpha")
    (prof / "config.yaml").write_text(SAMPLE_NO_HOOKS)
    cmd_env = {k: v for k, v in os.environ.items() if not k.startswith(("JUDGE_", "HERMES_", "SPARK_", "EDGE_"))}
    cmd_env["HOME"] = str(env.home)
    base = ["bash", str(env.judge / "install.sh"), "--hermes-home", str(prof), "--hermes-python", VENV_PY,
            "--hermes-src", str(env.src), "--site-env", str(env.site), "--unit-dir", str(env.units)]
    p = subprocess.run([*base, "--apply", "--with-units"], capture_output=True, text=True, env=cmd_env, timeout=60)
    assert p.returncode != 0 and "--profile alpha" in p.stderr and not env.units.exists()
    p = subprocess.run([*base, "--profile", "alpha"], capture_output=True, text=True, env=cmd_env, timeout=60)
    assert p.returncode != 0 and "not a profile's home" in p.stderr
    p = subprocess.run([*base, "--apply"], capture_output=True, text=True, env=cmd_env, timeout=60)
    assert p.returncode == 0, p.stderr                               # hooks into a profile: as before
    assert _managed(_yaml((prof / "config.yaml").read_text())["hooks"]["pre_tool_call"])
    assert (prof / "review" / "queue").is_dir()
