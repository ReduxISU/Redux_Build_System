from __future__ import annotations

import json
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from redux_build.context import RunContext
from redux_build.engines.base import Engine
from redux_build.models import Finding, Fragment, Status
from redux_build.runner import CmdResult
from redux_build.text import search


@dataclass(frozen=True)
class _Vuln:
    package: str
    version: str
    id: str
    # Every name the advisory goes by (PYSEC, GHSA, CVE) — the vulnerability service may report
    # the same advisory under a different primary id on the base run.
    names: frozenset[str]
    fixes: tuple[str, ...]


def _vulns(document: dict) -> list[_Vuln]:
    """Unique (package, advisory) pairs from pip-audit's JSON. pip-audit can list one advisory
    twice for a package, and a skipped dependency has no `vulns` key."""
    found: dict[tuple[str, str], _Vuln] = {}
    for dep in document["dependencies"]:
        for vuln in dep.get("vulns", []):
            key = (dep["name"].lower(), vuln["id"])
            found.setdefault(
                key,
                _Vuln(
                    package=dep["name"],
                    version=dep.get("version", ""),
                    id=vuln["id"],
                    names=frozenset([vuln["id"], *vuln.get("aliases", [])]),
                    fixes=tuple(vuln.get("fix_versions", [])),
                ),
            )
    return list(found.values())


def _seen(vuln: _Vuln, base: list[_Vuln]) -> bool:
    """Already on the base branch: same package, same advisory under any of its names. The
    version is ignored on purpose — moving between two vulnerable versions adds nothing.
    """
    return any(
        other.package.lower() == vuln.package.lower() and other.names & vuln.names
        for other in base
    )


def _finding(vuln: _Vuln, severity: str, note: str) -> Finding:
    fix = f"fixed in {', '.join(vuln.fixes)}" if vuln.fixes else "no fix released"
    return Finding(
        message=f"{fix}{note}",
        location=f"{vuln.package}@{vuln.version}",
        rule=vuln.id,
        severity=severity,
    )


def _plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


class UvEngine(Engine):
    """uv / Python toolchain (quantumsolver and the hub itself)."""

    name = "uv"
    order = [
        "audit",
        "format-check",
        "lint",
        "typecheck",
        "unit-test",
        "build",
        "integration-test",
        "push",
    ]

    def audit(self, ctx: RunContext) -> Fragment:
        """pip-audit what ships; on a pull request, fail only on what the PR adds.

        A full audit fails every PR while *any* advisory is open, so bumping A cannot go green
        until B is bumped in the same PR (#14). With a base ref, advisories already on the base
        branch are reported as warnings and only new ones fail. Without one (a push to `main`, a
        local run) the audit stays strict.
        """
        result, head, failed = self._pip_audit(ctx, ctx.cwd)
        if head is None:
            return self._fragment("audit", ctx, result, failed)
        if not head:
            return self._fragment(
                "audit", ctx, result, "no known vulnerabilities", status=Status.success
            )

        base_ref = ctx.audit_base
        base = self._base_vulns(ctx, base_ref) if base_ref else None
        if base is None:
            findings = [_finding(vuln, "error", "") for vuln in head]
            summary = _plural(len(head), "known vulnerability", "known vulnerabilities")
            if base_ref:
                summary += f" · could not read `{base_ref}` to compare"
            return self._fragment(
                "audit", ctx, result, summary, findings, Status.failure
            )

        new = [vuln for vuln in head if not _seen(vuln, base)]
        old = [vuln for vuln in head if _seen(vuln, base)]
        findings = [_finding(vuln, "error", "") for vuln in new] + [
            _finding(vuln, "warning", f" (already on `{base_ref}`)") for vuln in old
        ]
        already = f"{len(old)} already on `{base_ref}`"
        if new:
            summary = f"{len(new)} new" + (f" · {already}" if old else "")
            return self._fragment(
                "audit", ctx, result, summary, findings, Status.failure
            )
        return self._fragment(
            "audit", ctx, result, f"none new · {already}", findings, Status.warning
        )

    def _pip_audit(
        self, ctx: RunContext, project: Path
    ) -> tuple[CmdResult, list[_Vuln] | None, str]:
        """Export `project`'s locked runtime dependencies and pip-audit them.

        Returns the vulnerabilities found, or None and why when export or audit did not produce
        a report — a tool error must never read as a clean audit.
        """
        with tempfile.TemporaryDirectory() as scratch:
            req = Path(scratch) / "requirements.txt"
            # Only the export runs in `project`: `uv run` there would build the base project's
            # own environment, so pip-audit always runs from the repo's.
            here = replace(ctx, cwd=project)
            export = self._exec(
                [
                    "uv",
                    "export",
                    "--frozen",
                    "--no-dev",
                    "--no-emit-project",
                    "--no-hashes",
                    "--format",
                    "requirements-txt",
                    "--output-file",
                    str(req),
                ],
                here,
            )
            if not export.ok:
                return export, None, "uv export failed"
            # JSON on stdout; pip-audit's progress goes to stderr, kept out of the document.
            result = self._exec(
                ["uv", "run", "pip-audit", "-r", str(req), "--format", "json"],
                ctx,
                echo=False,
                merge_stderr=False,
            )
        result.duration_s = round(result.duration_s + export.duration_s, 2)
        # pip-audit exits 1 when it finds something, so the document — not the code — decides.
        try:
            return result, _vulns(json.loads(result.out)), ""
        except (json.JSONDecodeError, AttributeError, KeyError, TypeError):
            if result.err.strip():
                print(result.err.rstrip())
            return result, None, "pip-audit failed"

    def _base_vulns(self, ctx: RunContext, ref: str) -> list[_Vuln] | None:
        """Audit `ref`'s lockfile, or None when it cannot be read — then the caller falls back
        to the strict audit rather than guessing."""
        with tempfile.TemporaryDirectory() as scratch:
            for name in ("pyproject.toml", "uv.lock"):
                # In CI the checkout belongs to the runner's user, not the devcontainer's, and
                # git refuses an unowned repo unless told it is safe.
                shown = self._exec(
                    ["git", "-c", "safe.directory=*", "show", f"{ref}:{name}"],
                    ctx,
                    echo=False,
                    merge_stderr=False,
                )
                if not shown.ok:
                    print(f"rbs: cannot read {name} at {ref}: {shown.err.strip()}")
                    return None
                (Path(scratch) / name).write_text(shown.out, encoding="utf-8")
            print(f"rbs: auditing {ref} to compare")
            _, base, _ = self._pip_audit(ctx, Path(scratch))
        return base

    def format_check(self, ctx: RunContext) -> Fragment:
        result = self._exec(["uv", "run", "black", "--check", "."], ctx)
        summary = (
            "all files formatted"
            if result.ok
            else search(
                r"\d+ files? would be reformatted", result.out, "needs formatting"
            )
        )
        return self._fragment("format-check", ctx, result, summary)

    def lint(self, ctx: RunContext) -> Fragment:
        result = self._exec(["uv", "run", "ruff", "check", "."], ctx)
        summary = (
            "0 issues"
            if result.ok
            else search(r"Found \d+ error\w*", result.out, "lint issues found")
        )
        return self._fragment("lint", ctx, result, summary)

    def variants(self, operation: str) -> list[str]:
        if operation != "unit-test":
            return []
        return [
            str(version)
            for version in self.config.get("unit-test", {}).get("python-versions", [])
        ]

    def unit_test(self, ctx: RunContext) -> Fragment:
        cmd = ["uv", "run"]
        python = _python_version(ctx.variant)
        if python:
            # uv fetches the interpreter on demand, so one container covers the whole version
            # matrix — no second devcontainer build per leg.
            cmd += ["--python", python]
        cmd += ["pytest", "-v"]
        package = self.config.get("package")
        if package:
            cov_min = self.config.get("unit-test", {}).get("coverage-min", 0)
            cmd += [f"--cov={package}", f"--cov-fail-under={cov_min}"]
        result = self._exec(cmd, ctx)
        return self._fragment("unit-test", ctx, result, _test_summary(result.out))


def _python_version(variant: str) -> str:
    """Interpreter a variant selects: `3.12` and `py3.12` both mean 3.12.

    Any other label (a plain matrix tag) selects nothing and the default interpreter is used.
    """
    match = re.fullmatch(r"(?:py)?(\d+\.\d+)", variant.strip())
    return match.group(1) if match else ""


def _test_summary(out: str) -> str:
    passed = search(r"\d+ passed", out, "")
    failed = search(r"\d+ failed", out, "")
    parts = [part for part in (failed, passed) if part]
    text = " · ".join(parts) if parts else "no tests reported"
    coverage = re.search(r"TOTAL.*?(\d+)%", out)
    if coverage:
        text += f" · coverage {coverage.group(1)}%"
    return text
