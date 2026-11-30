import json

from redux_build.context import RunContext
from redux_build.engines import base as basemod
from redux_build.engines import uv as uvmod
from redux_build.models import Status
from redux_build.runner import CmdResult


def _ctx(tmp_path):
    return RunContext(cwd=tmp_path, is_github=False, variant="py3.12", env={})


def _fixed(rc, out):
    def _run(*_args, **_kwargs):
        return CmdResult(rc=rc, out=out, duration_s=0.1)

    return _run


def test_lint_success(tmp_path, monkeypatch):
    monkeypatch.setattr(basemod, "run", _fixed(0, "All checks passed!"))
    frag = uvmod.UvEngine({}).lint(_ctx(tmp_path))
    assert frag.status == Status.success
    assert frag.summary == "0 issues"
    assert frag.variant == "py3.12"


def test_lint_failure_parses_count(tmp_path, monkeypatch):
    monkeypatch.setattr(basemod, "run", _fixed(1, "Found 3 errors."))
    frag = uvmod.UvEngine({}).lint(_ctx(tmp_path))
    assert frag.status == Status.failure
    assert "3 error" in frag.summary


def test_format_check_failure_parses_count(tmp_path, monkeypatch):
    monkeypatch.setattr(basemod, "run", _fixed(1, "2 files would be reformatted"))
    frag = uvmod.UvEngine({}).format_check(_ctx(tmp_path))
    assert frag.status == Status.failure
    assert frag.summary == "2 files would be reformatted"


def test_unit_test_success_parses_pass_and_coverage(tmp_path, monkeypatch):
    out = "test_x PASSED\n=== 142 passed in 3.4s ===\nTOTAL   100   9   91%\n"
    monkeypatch.setattr(basemod, "run", _fixed(0, out))
    config = {"package": "pkg", "unit-test": {"coverage-min": 85}}
    frag = uvmod.UvEngine(config).unit_test(_ctx(tmp_path))
    assert frag.status == Status.success
    assert "142 passed" in frag.summary
    assert "coverage 91%" in frag.summary


def test_unit_test_failure_reports_failed_count(tmp_path, monkeypatch):
    monkeypatch.setattr(basemod, "run", _fixed(1, "=== 3 failed, 139 passed in 4s ==="))
    frag = uvmod.UvEngine({"package": "pkg"}).unit_test(_ctx(tmp_path))
    assert frag.status == Status.failure
    assert "3 failed" in frag.summary


# ── audit (#14: base vs. head) ───────────────────────────────────────────────


REQUESTS = {
    "name": "requests",
    "version": "2.25.0",
    "vulns": [
        {
            "id": "PYSEC-2023-74",
            "aliases": ["CVE-2023-32681", "GHSA-j8r2-6x86-q33q"],
            "fix_versions": ["2.31.0"],
        }
    ],
}
URLLIB3 = {
    "name": "urllib3",
    "version": "1.26.4",
    "vulns": [
        {"id": "PYSEC-2021-108", "aliases": ["CVE-2021-33503"], "fix_versions": []}
    ],
}


def _doc(*deps):
    return json.dumps({"dependencies": list(deps), "fixes": []})


def _auditor(head, base=None, git_ok=True, export_ok=True):
    """Fake `run`: the scratch-dir export marks the base run, so pip-audit answers with the base
    document after a base export and the head document otherwise."""
    calls = []
    state = {"base": False}

    def _run(cmd, cwd, **_kwargs):
        calls.append(cmd)
        if cmd[:2] == ["uv", "export"]:
            state["base"] = cwd.name != "repo"
            return CmdResult(rc=0 if export_ok else 2, out="", duration_s=0.1)
        if cmd[0] == "git":
            return CmdResult(
                rc=0 if git_ok else 128,
                out="[project]\n",
                duration_s=0.0,
                err="" if git_ok else "fatal: invalid object name",
            )
        document = base if state["base"] else head
        found = json.loads(document)["dependencies"]
        rc = 1 if any(dep.get("vulns") for dep in found) else 0
        return CmdResult(rc=rc, out=document, duration_s=0.2)

    return _run, calls


def _repo(tmp_path, env=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    return RunContext(cwd=repo, is_github=False, env=env or {})


PR = {"GITHUB_BASE_REF": "main"}


def test_audit_clean(tmp_path, monkeypatch):
    fake, _ = _auditor(_doc({"name": "six", "version": "1.0", "vulns": []}))
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path, PR))
    assert frag.status == Status.success
    assert frag.summary == "no known vulnerabilities"


def test_audit_without_base_fails_on_any_vulnerability(tmp_path, monkeypatch):
    fake, calls = _auditor(_doc(REQUESTS))
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path))
    assert frag.status == Status.failure
    assert frag.summary == "1 known vulnerability"
    assert not any(cmd[0] == "git" for cmd in calls)
    [finding] = frag.findings
    assert finding.location == "requests@2.25.0"
    assert finding.rule == "PYSEC-2023-74"
    assert finding.message == "fixed in 2.31.0"


def test_audit_passes_with_warning_when_every_vulnerability_is_already_on_base(
    tmp_path, monkeypatch
):
    # The PR bumped some other package; requests and urllib3 were already vulnerable on main.
    fake, _ = _auditor(_doc(REQUESTS, URLLIB3), base=_doc(REQUESTS, URLLIB3))
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path, PR))
    assert frag.status == Status.warning
    assert frag.ok
    assert frag.summary == "none new · 2 already on `origin/main`"
    assert {f.severity for f in frag.findings} == {"warning"}


def test_audit_partial_fix_goes_green(tmp_path, monkeypatch):
    # Jason's case: main has A and B vulnerable, the PR fixes only A.
    fake, _ = _auditor(_doc(URLLIB3), base=_doc(REQUESTS, URLLIB3))
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path, PR))
    assert frag.ok
    assert frag.summary == "none new · 1 already on `origin/main`"


def test_audit_fails_only_on_what_the_pr_adds(tmp_path, monkeypatch):
    fake, _ = _auditor(_doc(REQUESTS, URLLIB3), base=_doc(URLLIB3))
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path, PR))
    assert frag.status == Status.failure
    assert frag.summary == "1 new · 1 already on `origin/main`"
    new, old = frag.findings
    assert (new.location, new.severity) == ("requests@2.25.0", "error")
    assert (old.location, old.severity) == ("urllib3@1.26.4", "warning")
    assert old.message == "no fix released (already on `origin/main`)"


def test_audit_matches_an_advisory_by_alias_and_ignores_the_version(
    tmp_path, monkeypatch
):
    # Base reported the same advisory under its GHSA id, at an older version.
    on_base = {
        "name": "Requests",
        "version": "2.20.0",
        "vulns": [{"id": "GHSA-j8r2-6x86-q33q", "aliases": [], "fix_versions": []}],
    }
    fake, _ = _auditor(_doc(REQUESTS), base=_doc(on_base))
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path, PR))
    assert frag.status == Status.warning


def test_audit_counts_a_repeated_advisory_once(tmp_path, monkeypatch):
    doubled = {**REQUESTS, "vulns": REQUESTS["vulns"] * 2}
    fake, _ = _auditor(_doc(doubled))
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path))
    assert frag.summary == "1 known vulnerability"


def test_audit_falls_back_to_strict_when_base_is_unreadable(tmp_path, monkeypatch):
    fake, _ = _auditor(_doc(REQUESTS), git_ok=False)
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path, PR))
    assert frag.status == Status.failure
    assert frag.summary == (
        "1 known vulnerability · could not read `origin/main` to compare"
    )


def test_audit_explicit_base_overrides_pull_request_target(tmp_path, monkeypatch):
    fake, calls = _auditor(_doc(REQUESTS), base=_doc(REQUESTS))
    monkeypatch.setattr(basemod, "run", fake)
    env = {**PR, "RBS_AUDIT_BASE": "v1.2"}
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path, env))
    assert "v1.2:uv.lock" in [cmd[-1] for cmd in calls if cmd[0] == "git"]
    assert frag.summary == "none new · 1 already on `v1.2`"


def test_audit_export_failure_is_a_failure(tmp_path, monkeypatch):
    fake, _ = _auditor(_doc(), export_ok=False)
    monkeypatch.setattr(basemod, "run", fake)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path))
    assert frag.status == Status.failure
    assert frag.summary == "uv export failed"


def test_audit_unparseable_output_is_never_a_pass(tmp_path, monkeypatch):
    def _run(cmd, cwd, **_kwargs):
        if cmd[:2] == ["uv", "export"]:
            return CmdResult(rc=0, out="", duration_s=0.1)
        return CmdResult(rc=1, out="Traceback ...", duration_s=0.1, err="boom")

    monkeypatch.setattr(basemod, "run", _run)
    frag = uvmod.UvEngine({}).audit(_repo(tmp_path))
    assert frag.status == Status.failure
    assert frag.summary == "pip-audit failed"
