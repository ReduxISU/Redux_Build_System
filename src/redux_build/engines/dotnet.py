from __future__ import annotations

import json
import re
import tarfile
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from xml.etree import ElementTree

from redux_build.context import RunContext
from redux_build.engines.base import Engine
from redux_build.models import Finding, Fragment, Status
from redux_build.runner import CmdResult
from redux_build.text import relative

CONFIGURATION = "Release"

_SEVERITY_ORDER = ["critical", "high", "moderate", "low", "error", "warning"]

# MSBuild diagnostic line, emitted identically by `dotnet build` and `dotnet format`:
#   src/File.cs(46,25): error WHITESPACE: Fix whitespace formatting. [/src/proj.csproj]
# Held to one line ([ \t]*, [^(\n]*): otherwise the file name can begin on the build line before
# it ("API -> …/API.dll" + newline + "src/File.cs"), so each copy MSBuild prints gets its own
# location and survives the dedupe in _diagnostics (#8).
_DIAGNOSTIC = re.compile(
    r"^[ \t]*(?P<file>[^\s(][^(\n]*)\((?P<line>\d+),\d+\):\s+"
    r"(?P<severity>error|warning)\s+(?P<code>[^:\s]+):\s+(?P<message>.*)$",
    re.MULTILINE,
)
_PROJECT_SUFFIX = re.compile(r"\s*\[[^\]]*\]\s*$")


class DotnetEngine(Engine):
    """.NET SDK toolchain (Redux).

    The SDK is the whole toolchain — no third-party linter or formatter to install. `lint` is
    `dotnet build`, which is a real gate here because Directory.Build.props sets
    `TreatWarningsAsErrors`; analyzer and compiler diagnostics both surface through it.
    """

    name = "dotnet"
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
        """List vulnerable packages; on a pull request, fail only on what the PR adds (#14).

        `dotnet list package` exits 0 whether or not it found anything, so the document — not
        the exit code — decides."""
        result = self._list_vulnerable(ctx)
        findings = _safe(_audit_findings, result.out)
        if not findings:
            return self._fragment("audit", ctx, result, "no known vulnerabilities")
        return self._audit_against_base(
            ctx,
            result,
            findings,
            _severity_summary,
            lambda ref: self._base_audit(ctx, ref),
        )

    def _list_vulnerable(self, ctx: RunContext) -> CmdResult:
        return self._exec(
            self._dotnet(
                ctx,
                "list",
                "package",
                "--vulnerable",
                "--include-transitive",
                "--format",
                "json",
            ),
            ctx,
            echo=False,
            merge_stderr=False,
        )

    def _base_audit(self, ctx: RunContext, ref: str) -> list[Finding] | None:
        """List `ref`'s vulnerable packages. Unlike a lockfile, NuGet's graph lives in every
        project file plus the props/targets they import, so the whole tree at `ref` is
        exported (no history) and restored. None when any step fails."""
        with tempfile.TemporaryDirectory() as scratch:
            here = Path(scratch)
            tarball = here / "base.tar"
            # See Engine._show for why safe.directory.
            exported = self._exec(
                [
                    "git",
                    "-c",
                    "safe.directory=*",
                    "archive",
                    "--format=tar",
                    "-o",
                    str(tarball),
                    ref,
                ],
                ctx,
                echo=False,
                merge_stderr=False,
            )
            if not exported.ok:
                print(f"rbs: cannot export {ref}: {exported.err.strip()}")
                return None
            tree = here / "tree"
            with tarfile.open(tarball) as archive:
                archive.extractall(tree, filter="data")
            base = replace(ctx, cwd=tree)
            print(f"rbs: auditing {ref} to compare")
            restored = self._exec(self._dotnet(base, "restore"), base, echo=False)
            if not restored.ok:
                print(f"rbs: cannot restore {ref}:\n{restored.out.rstrip()}")
                return None
            result = self._list_vulnerable(base)
        try:
            return _audit_findings(result.out)
        except (json.JSONDecodeError, AttributeError, TypeError, KeyError):
            print(f"rbs: listing {ref}'s packages produced no report")
            return None

    def format_check(self, ctx: RunContext) -> Fragment:
        result = self._exec(
            self._dotnet(ctx, "format", "--verify-no-changes"), ctx, echo=False
        )
        findings = _diagnostics(result.out, ctx.cwd)
        summary = (
            "all files formatted" if not findings else _file_summary(findings, "need")
        )
        return self._fragment("format-check", ctx, result, summary, findings)

    def lint(self, ctx: RunContext) -> Fragment:
        result = self._exec(
            self._dotnet(ctx, "build", "-c", CONFIGURATION), ctx, echo=False
        )
        findings = _diagnostics(result.out, ctx.cwd)
        return self._fragment(
            "lint", ctx, result, _lint_summary(result, findings), findings
        )

    def typecheck(self, ctx: RunContext) -> Fragment:
        # The C# compiler is the type checker, and `lint` already runs it under
        # TreatWarningsAsErrors — a second pass would report the same diagnostics twice.
        return self.skipped("typecheck", "covered by `lint` (dotnet build)", ctx)

    def unit_test(self, ctx: RunContext) -> Fragment:
        # Coverage goes to a fresh temp dir so a previous run's report can never be counted;
        # instrumentation needs a real build, so this deliberately does not pass --no-build.
        with tempfile.TemporaryDirectory() as results:
            result = self._exec(
                self._dotnet(
                    ctx,
                    "test",
                    "-c",
                    CONFIGURATION,
                    "--collect",
                    "XPlat Code Coverage",
                    "--results-directory",
                    results,
                ),
                ctx,
            )
            coverage = _coverage(Path(results))
        minimum = self.config.get("unit-test", {}).get("coverage-min", 0)
        summary = _test_summary(result.out)
        status = None
        if coverage is not None:
            summary += f" · coverage {coverage:.0f}%"
            if coverage < minimum:
                summary += f" (min {minimum}%)"
                status = Status.failure
        return self._fragment(
            "unit-test",
            ctx,
            result,
            summary,
            status=status,
            metrics={"coverage": round(coverage, 1)} if coverage is not None else {},
        )

    def _dotnet(self, ctx: RunContext, verb: str, *args: str) -> list[str]:
        """`dotnet <verb> <solution> …` — the solution is named explicitly because a bare
        invocation errors MSB1011 when a .csproj sits beside the solution file, as it does here.
        """
        return ["dotnet", verb, _solution(self.config, ctx), *args]


def _solution(config: dict, ctx: RunContext) -> str:
    configured = config.get("solution")
    if configured:
        return configured
    for pattern in ("*.slnx", "*.sln"):
        matches = sorted(ctx.cwd.glob(pattern))
        if matches:
            return matches[0].name
    return "."


def _safe(parser, raw: str) -> list[Finding]:
    """A malformed tool document must not crash the run."""
    try:
        return parser(raw)
    except (json.JSONDecodeError, AttributeError, TypeError, KeyError):
        return []


def _audit_findings(raw: str) -> list[Finding]:
    findings = []
    for project in json.loads(raw).get("projects", []):
        for framework in project.get("frameworks") or []:
            for kind in ("topLevelPackages", "transitivePackages"):
                for package in framework.get(kind) or []:
                    findings += _package_findings(package)
    return _by_severity(findings)


def _package_findings(package: dict) -> list[Finding]:
    version = package.get("resolvedVersion", "")
    return [
        Finding(
            message=f"vulnerable dependency `{package.get('id', '')}`",
            location=f"{package.get('id', '')}@{version}",
            rule=vulnerability.get("advisoryurl", ""),
            severity=(vulnerability.get("severity") or "").lower(),
        )
        for vulnerability in package.get("vulnerabilities") or []
    ]


def _diagnostics(out: str, cwd: Path) -> list[Finding]:
    """MSBuild repeats a diagnostic once per referencing project, so dedupe on location."""
    seen = {}
    for match in _DIAGNOSTIC.finditer(out):
        location = f"{relative(match['file'].strip(), cwd)}:{match['line']}"
        key = (location, match["code"])
        seen.setdefault(
            key,
            Finding(
                message=_PROJECT_SUFFIX.sub("", match["message"]).strip(),
                location=location,
                rule=match["code"],
                severity=match["severity"],
            ),
        )
    return _by_severity(list(seen.values()))


def _by_severity(findings: list[Finding]) -> list[Finding]:
    def key(finding: Finding) -> tuple:
        rank = (
            _SEVERITY_ORDER.index(finding.severity)
            if finding.severity in _SEVERITY_ORDER
            else len(_SEVERITY_ORDER)
        )
        return (rank, finding.location)

    return sorted(findings, key=key)


def _severity_summary(findings: list[Finding]) -> str:
    tally = Counter(finding.severity or "unknown" for finding in findings)
    ordered = sorted(
        tally.items(),
        key=lambda item: (
            _SEVERITY_ORDER.index(item[0])
            if item[0] in _SEVERITY_ORDER
            else len(_SEVERITY_ORDER)
        ),
    )
    return " · ".join(f"{count} {severity}" for severity, count in ordered)


def _file_summary(findings: list[Finding], verb: str) -> str:
    files = {finding.location.rsplit(":", 1)[0] for finding in findings}
    return f"{len(files)} file{'s' if len(files) != 1 else ''} {verb} formatting"


def _lint_summary(result: CmdResult, findings: list[Finding]) -> str:
    tally = Counter(finding.severity for finding in findings)
    parts = [
        f"{tally[name]} {name}{'s' if tally[name] != 1 else ''}"
        for name in ("error", "warning")
        if tally[name]
    ]
    if parts:
        return ", ".join(parts)
    return "0 issues" if result.ok else "build failed"


def _coverage(results: Path) -> float | None:
    """Line coverage across every cobertura report the collector wrote.

    Summed rather than averaged so several test projects merge correctly. None when nothing was
    produced — a project without `coverlet.collector` simply gets no coverage gate.
    """
    covered = valid = 0
    for report in results.rglob("coverage.cobertura.xml"):
        try:
            root = ElementTree.parse(report).getroot()
        except ElementTree.ParseError:
            continue
        covered += int(root.get("lines-covered", 0))
        valid += int(root.get("lines-valid", 0))
    return 100 * covered / valid if valid else None


def _test_summary(out: str) -> str:
    # "Passed!  - Failed:     0, Passed:   680, Skipped:     0, Total:   680, Duration: 4 s"
    parts = []
    for label in ("Failed", "Passed", "Skipped"):
        match = re.search(rf"{label}:\s+(\d+)", out)
        count = int(match.group(1)) if match else 0
        if count:
            parts.append(f"{count} {label.lower()}")
    return " · ".join(parts) if parts else "no tests reported"
