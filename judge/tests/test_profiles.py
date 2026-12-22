"""Hermes profiles: every profile's review queue is served by its own judge-review@<profile> runner.

`hermes -p NAME` runs with HERMES_HOME=<root>/profiles/NAME, so its hooks enqueue to <root>/profiles/NAME/review.
These tests cover the name/dir mapping (lib/config), the rendered template run against a temp profile tree, the
shared frontier budget, the profile note in findings, alerts of an instance, and the warning for a profile whose
queue nobody judges. Temp dirs only; no systemd, no judge backend, no network.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

JUDGE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(JUDGE))
sys.path.insert(0, str(JUDGE / "runner"))
from lib import config, queue as q  # noqa: E402
import alert as AL  # noqa: E402
import run_judge as RJ  # noqa: E402

FINDINGS = JUDGE / "bin" / "judge-findings"
RID = "20261004T160000Z-abc123-completion"


def _review(home: Path) -> Path:
    for d in ("queue", "queue/deferred", "evidence", "findings", "acks", "done"):
        (home / "review" / d).mkdir(parents=True, exist_ok=True)
    return home / "review"


def _request(review: Path, rid=RID, session="20261004_160000_abc123", age_min=0) -> Path:
    p = review / "queue" / f"{rid}.json"
    p.write_text(json.dumps({"id": rid, "kind": "completion", "session": session}))
    if age_min:
        old = time.time() - age_min * 60
        os.utime(p, (old, old))
    return p


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A default Hermes home with profiles alpha and beta (and a directory that is not a valid profile name)."""
    root = tmp_path / "hermes"
    _review(root)
    for name in ("alpha", "beta"):
        _review(root / "profiles" / name)
    (root / "profiles" / "bad name").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setenv("JUDGE_REVIEW_DIR", str(root / "review"))
    monkeypatch.setenv("SITE_ENV", str(tmp_path / "no-site.env"))
    for k in ("JUDGE_USAGE_DIR", "JUDGE_STALL_MINUTES", "JUDGE_MODE", "JUDGE_FRONTIER_DAILY_MAX"):
        monkeypatch.delenv(k, raising=False)
    return root


def _as_profile(monkeypatch, root: Path, name: str) -> Path:
    home = root / "profiles" / name
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("JUDGE_REVIEW_DIR", str(home / "review"))
    return home / "review"


# ---------------------------------------------------------------- name <-> directory
def test_split_profile_and_unit_names():
    assert config.split_profile("/h/.hermes/profiles/alpha") == ("/h/.hermes", "alpha")
    assert config.split_profile("/h/.hermes/profiles/alpha/") == ("/h/.hermes", "alpha")
    assert config.split_profile("/h/.hermes") == ("/h/.hermes", "")
    assert config.split_profile("/h/profiles") == ("/h/profiles", "")
    assert config.split_profile("/h/.hermes/profiles/bad name") == ("/h/.hermes/profiles/bad name", "")
    assert config.split_profile("/h/.hermes/profiles/-x")[1] == ""
    assert config.runner_units() == ("judge-review.service", "judge-review.path", "judge-review.timer")
    assert config.runner_units("alpha") == ("judge-review@alpha.service", "judge-review@alpha.path",
                                            "judge-review@alpha.timer")


def test_hooks_of_a_profile_resolve_to_its_own_review_dir(tree):
    """The mechanism: the review dir follows HERMES_HOME (what Hermes sets for `-p NAME`) unless
    JUDGE_REVIEW_DIR is set explicitly."""
    home = tree / "profiles" / "alpha"
    cfg = config.load_config(environ={"HERMES_HOME": str(home), "HOME": str(tree.parent)})
    assert cfg["JUDGE_REVIEW_DIR"] == str(home / "review")
    assert config.profile_name(cfg) == "alpha" and config.hermes_root(cfg) == tree
    assert list(config.profile_homes(cfg)) == ["alpha", "beta"]           # the invalid name is left out
    root_cfg = config.load_config(environ={"HERMES_HOME": str(tree), "HOME": str(tree.parent)})
    assert config.profile_name(root_cfg) == "" and list(config.profile_homes(root_cfg)) == ["alpha", "beta"]


# ---------------------------------------------------------------- the rendered template, run for real
def _render_service(tree: Path) -> str:
    text = (JUDGE / "runner" / "units" / "judge-review@.service").read_text()
    values = {"JUDGE_DIR": str(JUDGE), "JUDGE_PYTHON": sys.executable, "JUDGE_HERMES_ROOT": str(tree),
              "JUDGE_REVIEW_DIR": str(tree / "review")}
    return re.sub(r"\$\{([A-Z_]+)\}", lambda m: values[m.group(1)], text)


def test_instance_serves_only_its_profile_queue(tree, tmp_path):
    """ExecStart of judge-review@alpha.service, run as systemd would (with %i = alpha), judges alpha's queue and
    leaves the default home's and beta's alone. The request is Hermes' synthetic hook-test session, which the
    runner drops unjudged, so no judge backend is needed. An environment that names another review dir (what a
    JUDGE_REVIEW_DIR= line in judge.env would do through EnvironmentFile=) does not redirect the instance."""
    for home in (tree, tree / "profiles" / "alpha", tree / "profiles" / "beta"):
        _request(home / "review", session="test-session")
    line = next(ln for ln in _render_service(tree).splitlines() if ln.startswith("ExecStart="))
    argv = shlex.split(line[len("ExecStart="):].replace("%i", "alpha"))
    assert argv[0] == "/usr/bin/env" and argv[-1] == "--pending"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "JUDGE_ENV": str(tmp_path / "no-judge.env"),
           "SITE_ENV": str(tmp_path / "no-site.env"), "HERMES_HOME": str(tree),
           "JUDGE_REVIEW_DIR": str(tree / "review")}
    p = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=60)
    assert p.returncode == 0, p.stderr
    alpha = tree / "profiles" / "alpha" / "review"
    assert (alpha / "done" / f"{RID}.json").exists() and not (alpha / "queue" / f"{RID}.json").exists()
    assert "not judged" in (alpha / "runner.log").read_text()
    assert (alpha / ".runner.lock").exists()                              # its own lock: instances do not block each other
    for other in (tree / "review", tree / "profiles" / "beta" / "review"):
        assert (other / "queue" / f"{RID}.json").exists() and not (other / "runner.log").exists()


def test_one_frontier_budget_for_all_profiles(tree, monkeypatch):
    """JUDGE_USAGE_DIR (set by the template to the default home's review dir) makes usage.json shared."""
    monkeypatch.setenv("JUDGE_FRONTIER_DAILY_MAX", "2")
    assert RJ.frontier_budget_take()                                      # the default runner
    alpha = _as_profile(monkeypatch, tree, "alpha")
    monkeypatch.setenv("JUDGE_USAGE_DIR", str(tree / "review"))
    assert RJ.frontier_budget_take()
    assert not RJ.frontier_budget_take()                                  # cap reached across both
    assert json.loads((tree / "review" / "usage.json").read_text())["frontier_runs"] == 2
    assert not (alpha / "usage.json").exists()
    monkeypatch.delenv("JUDGE_USAGE_DIR")                                 # without it: per review dir, as before
    assert RJ.frontier_budget_take() and (alpha / "usage.json").exists()


def test_finding_names_the_profile(tree, monkeypatch):
    f = RJ.placeholder_finding(RID, "local", "none", "No review.", "x -> y", "z")
    RJ.write_finding(RID, f, ["n1"])
    assert json.loads((tree / "review" / "findings" / f"{RID}.json").read_text())["notes"] == ["n1"]
    alpha = _as_profile(monkeypatch, tree, "alpha")
    f = RJ.placeholder_finding(RID, "local", "none", "No review.", "x -> y", "z")
    RJ.write_finding(RID, f, ["n1"])
    assert json.loads((alpha / "findings" / f"{RID}.json").read_text())["notes"] == ["n1", "hermes profile: alpha"]


# ---------------------------------------------------------------- alerts
def test_alert_of_an_instance_names_the_profile_and_its_units():
    assert AL.profile_of("judge-review@alpha.service") == "alpha" and AL.profile_of("judge-review.service") == ""
    assert AL.profile_of("judge-review@a b.service") == ""
    msg = AL.message("judge-review@alpha.path", env={"MONITOR_SERVICE_RESULT": "unit-start-limit-hit"})
    assert "ALERT: judge unit judge-review@alpha.path failed (result=unit-start-limit-hit)" in msg
    assert "Hermes profile alpha" in msg
    assert ("Fix: systemctl --user reset-failed judge-review@alpha.service judge-review@alpha.path && "
            "systemctl --user start judge-review@alpha.path") in msg
    assert AL.message("judge-review.service").endswith(AL.FIX) and AL.fix_command() == AL.FIX


def test_alert_unit_run_for_an_instance_logs_to_the_default_runner_log(tree, tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "JUDGE_ENV": str(tmp_path / "no-judge.env"),
           "SITE_ENV": str(tmp_path / "no-site.env"), "JUDGE_REVIEW_DIR": str(tree / "review")}
    p = subprocess.run([sys.executable, str(JUDGE / "runner" / "alert.py"), "judge-review@alpha.service"],
                       capture_output=True, text=True, env=env, timeout=30)
    assert p.returncode == 0
    line = (tree / "review" / "runner.log").read_text()
    assert "judge-review@alpha.service failed" in line and "reset-failed judge-review@alpha.service" in line


# ---------------------------------------------------------------- a profile nobody judges
def test_profile_stalls_names_only_profiles_with_old_ready_requests(tree, monkeypatch):
    assert q.profile_stalls() == []
    _request(tree / "profiles" / "alpha" / "review", age_min=20)
    _request(tree / "profiles" / "beta" / "review", age_min=1)            # fresh: its runner may just be busy
    _request(tree / "review", age_min=20)                                 # the default queue is not a profile
    st = q.profile_stalls()
    assert [s["profile"] for s in st] == ["alpha"] and st[0]["count"] == 1 and st[0]["oldest"] == RID
    assert st[0]["review_dir"] == str(tree / "profiles" / "alpha" / "review")
    line = q.profile_stall_line(st[0])
    assert "Hermes profile alpha is not being judged" in line
    assert "judge/install.sh --profile alpha --apply --start" in line and "judge-review@alpha.path" in line
    assert q.profile_stalls(minutes=0) == []                              # JUDGE_STALL_MINUTES=0: off
    _as_profile(monkeypatch, tree, "beta")                                # seen from a profile: siblings, not itself
    _request(tree / "profiles" / "beta" / "review", rid=RID.replace("abc123", "bbb222"), age_min=30)
    assert [s["profile"] for s in q.profile_stalls()] == ["alpha"]
    assert "judge-review@beta.path" in q.stall_line(q.stall_status(tree / "profiles" / "beta" / "review"))


def test_default_runner_warns_once_per_stall_about_an_unserved_profile(tree):
    alpha = tree / "profiles" / "alpha" / "review"
    _request(alpha, age_min=20)
    assert RJ.main(["--pending"]) == 0                                    # a warning never fails the run
    log = (tree / "review" / "runner.log").read_text()
    assert log.count("Hermes profile alpha is not being judged") == 1 and "--profile alpha" in log
    assert (alpha / "queue" / f"{RID}.json").exists()                     # the default runner does not judge it
    assert RJ.main(["--pending"]) == 0                                    # same stall: not logged again
    assert (tree / "review" / "runner.log").read_text().count("is not being judged") == 1
    (alpha / "queue" / f"{RID}.json").unlink()                            # served meanwhile
    assert RJ.main(["--pending"]) == 0
    assert json.loads((tree / "review" / RJ.PROFILE_WARN_STATE).read_text()) == {}
    _request(alpha, rid=RID.replace("abc123", "ccc333"), age_min=20)      # a new stall is a new warning
    assert RJ.main(["--pending"]) == 0
    assert (tree / "review" / "runner.log").read_text().count("is not being judged") == 2


def test_profile_runner_does_not_report_other_profiles(tree, monkeypatch):
    _request(tree / "profiles" / "alpha" / "review", age_min=20)
    beta = _as_profile(monkeypatch, tree, "beta")
    assert RJ.warn_unserved_profiles() == [] and RJ.main(["--pending"]) == 0
    assert not (beta / "runner.log").exists() and not (beta / RJ.PROFILE_WARN_STATE).exists()


def test_judge_findings_warns_about_an_unserved_profile(tree, tmp_path):
    _request(tree / "profiles" / "alpha" / "review", age_min=20)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "JUDGE_ENV": str(tmp_path / "no-judge.env"),
           "SITE_ENV": str(tmp_path / "no-site.env"), "HERMES_HOME": str(tree), "JUDGE_MODE": "local",
           "JUDGE_REVIEW_DIR": str(tree / "review"), "JUDGE_CHECK_UNITS": "0", "NO_COLOR": "1"}
    p = subprocess.run([sys.executable, str(FINDINGS)], capture_output=True, text=True, env=env, timeout=30)
    assert p.returncode == 0, p.stderr
    assert "WARNING: Hermes profile alpha is not being judged: 1 review request(s)" in p.stderr
    assert "beta" not in p.stderr


def test_judge_findings_in_a_profile_checks_that_profiles_units(tree, tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    calls = tmp_path / "calls.log"
    (stub / "systemctl").write_text(f"#!/bin/sh\necho \"$*\" >> {calls}\nprintf 'failed\\nactive\\nactive\\n'\n")
    (stub / "systemctl").chmod(0o755)
    home = tree / "profiles" / "alpha"
    env = {"PATH": f"{stub}:{os.environ['PATH']}", "HOME": str(tmp_path / "home"),
           "JUDGE_ENV": str(tmp_path / "no-judge.env"), "SITE_ENV": str(tmp_path / "no-site.env"),
           "HERMES_HOME": str(home), "JUDGE_MODE": "local", "JUDGE_CHECK_UNITS": "1", "NO_COLOR": "1"}
    p = subprocess.run([sys.executable, str(FINDINGS)], capture_output=True, text=True, env=env, timeout=30)
    assert p.returncode == 0, p.stderr
    assert calls.read_text().strip() == ("--user is-failed judge-review@alpha.service judge-review@alpha.path "
                                         "judge-review@alpha.timer")
    assert "judge-review@alpha.service failed" in p.stderr
    assert "reset-failed judge-review@alpha.service judge-review@alpha.path" in p.stderr
