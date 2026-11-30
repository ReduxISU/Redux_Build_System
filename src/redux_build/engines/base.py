from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from redux_build import docker, stack
from redux_build.context import RunContext
from redux_build.models import Finding, Fragment, Status
from redux_build.runner import CmdResult, run
from redux_build.text import search, test_counts


class Engine:
    """A toolchain module. Concrete engines implement the operations they support;
    unimplemented operations report `skipped` rather than fail.

    Toolchain operations (audit/format-check/lint/typecheck/unit-test) are overridden per engine.
    Container operations (build/integration-test/push) are identical across toolchains and
    are implemented here; an engine may still override them."""

    name: str = ""
    order: list[str] = []

    # Operations that cannot run unless their prerequisites succeeded — you cannot test an
    # artifact that failed to build. Quality gates (audit/format-check/lint/typecheck/unit-test)
    # deliberately have no prerequisites: they always run so one CI pass reports every problem.
    #
    # `push` is the exception that requires *everything*: an image in the registry has to mean
    # every gate passed, not merely that it built. A `skipped` gate does not block.
    requires: dict[str, list[str]] = {
        "integration-test": ["build"],
        "push": [
            "audit",
            "format-check",
            "lint",
            "typecheck",
            "unit-test",
            "build",
            "integration-test",
        ],
    }

    def __init__(self, config: dict):
        self.config = config

    def variants(self, operation: str) -> list[str]:
        """Labels this operation repeats over — e.g. interpreter versions for a test matrix.

        Empty means run it once. Fanning out here rather than in a workflow matrix keeps the
        whole run inside one container instead of rebuilding the image per leg.
        """
        return []

    def skipped(self, operation: str, reason: str, ctx: RunContext) -> Fragment:
        # ctx supplies the variant: fragment filenames are keyed on it, so a skipped
        # operation without one would clobber its sibling across a matrix run.
        return Fragment(
            engine=self.name,
            operation=operation,
            status=Status.skipped,
            summary=reason,
            variant=ctx.variant,
        )

    def audit(self, ctx: RunContext) -> Fragment:
        return self.skipped("audit", "not implemented", ctx)

    def format_check(self, ctx: RunContext) -> Fragment:
        return self.skipped("format-check", "not implemented", ctx)

    def lint(self, ctx: RunContext) -> Fragment:
        return self.skipped("lint", "not implemented", ctx)

    def typecheck(self, ctx: RunContext) -> Fragment:
        return self.skipped("typecheck", "not implemented", ctx)

    def unit_test(self, ctx: RunContext) -> Fragment:
        return self.skipped("unit-test", "not implemented", ctx)

    def build(self, ctx: RunContext) -> Fragment:
        artifact = self.config.get("artifact", {})
        dockerfile = ctx.cwd / artifact.get("dockerfile", "Dockerfile")
        if not dockerfile.is_file():
            return self.skipped("build", f"no {dockerfile.name}", ctx)
        hook, note = self._pre_build(ctx)
        # An optional hook's failure builds anyway but marks the row, so a best-effort step that
        # failed (counts left at zero, say) is still visible in the report.
        optional = self.config.get("build", {}).get("pre-command-optional", False)
        hook_failed = bool(hook) and not hook.ok
        if hook_failed and not optional:
            return self._fragment("build", ctx, hook, "pre-command failed")
        if hook_failed:
            note = " · pre-command failed, built without it"
        tag = docker.local_tag(self.config)
        # No `type=gha` cache: under devcontainers/ci the default buildx driver cannot export
        # cache and the runner's ACTIONS_* env is not forwarded, so the flags fail the build.
        cmd = ["docker", "buildx", "build", "--load", "-f", str(dockerfile), "-t", tag]
        cmd.append(artifact.get("context", "."))
        result = self._exec(cmd, ctx)
        if hook:
            result.duration_s = round(result.duration_s + hook.duration_s, 2)
        if not result.ok:
            return self._fragment("build", ctx, result, "docker build failed")
        size = docker.image_size(ctx, tag)
        summary = f"built `{tag}`" + (f" · {size}" if size else "") + note
        status = Status.warning if hook_failed else None
        return self._fragment("build", ctx, result, summary, status=status)

    def _pre_build(self, ctx: RunContext) -> tuple[CmdResult | None, str]:
        """Run `[build] pre-command` ahead of `docker build`; returns its result (None when it did
        not run) and a note for the summary.

        It exists to stamp build-time data (e.g. counts fetched with GITHUB_TOKEN) into files the
        image copies — a step a caller cannot otherwise inject, since the reusable workflow runs
        the build. It runs only in CI unless `pre-command-local` opts in: such a hook typically
        rewrites tracked files, and doing that on a laptop leaves a dirty tree one commit away
        from being checked in.
        """
        build = self.config.get("build", {})
        command = build.get("pre-command")
        if not command:
            return None, ""
        if not (ctx.is_github or build.get("pre-command-local", False)):
            return None, " · pre-command skipped outside CI"
        return self._exec(command, ctx, env=ctx.env, shell=True), " · ran pre-command"

    def integration_test(self, ctx: RunContext) -> Fragment:
        """Run the repo's integration suite against the image `build` just produced.

        The artifact is started in a throwaway network alongside whatever services it needs, and
        the suite is pointed at it via RBS_BASE_URL. The bytes under test are the bytes that ship
        — nothing round-trips through a registry first.
        """
        integration = self.config.get("integration", {})
        command = integration.get("command")
        if not command:
            return self.skipped("integration-test", "no [integration] command", ctx)

        services = stack.plan(self.config)
        artifact = services[-1]
        started = time.monotonic()
        topology = stack.bring_up(ctx, services, stack.run_id(self.config))
        try:
            timeout = int(integration.get("timeout", stack.DEFAULT_TIMEOUT_S))
            unready = stack.wait_until_ready(ctx, topology, services, timeout)
            if unready:
                return self._unready(unready, topology, ctx, started, timeout)
            result = self._exec(
                command,
                ctx,
                env={**ctx.env, **stack.test_env(topology, artifact)},
                shell=True,
            )
            counts = test_counts(result.out)
            summary = f"{artifact.health_path} ready" + (
                f" · {counts}" if counts else ""
            )
            return self._fragment(
                "integration-test",
                ctx,
                result,
                summary if result.ok else counts or "tests failed",
            )
        finally:
            # The only cleanup hook there is: `cli._execute` has no lifecycle, so a container
            # left behind here is left behind for good.
            stack.tear_down(ctx, topology)

    def _unready(
        self,
        name: str,
        topology: stack.Stack,
        ctx: RunContext,
        started: float,
        timeout: int,
    ) -> Fragment:
        container = f"{topology.network}-{name}"
        result = CmdResult(
            rc=1, out="", duration_s=round(time.monotonic() - started, 2)
        )
        findings = [
            Finding(message=line, location=name, severity="error")
            for line in docker.logs(ctx, container)
        ]
        reason = _unready_reason(ctx, name, container, topology, timeout)
        return self._fragment(
            "integration-test", ctx, result, f"`{name}` {reason}", findings=findings
        )

    def push(self, ctx: RunContext) -> Fragment:
        """Retag the image `integration-test` just passed and push it to the registry.

        Only from CI, and only on the configured branch: a laptop must never be able to put an
        untested image where prod pulls from. Anywhere else this reports `skipped`, so a PR's
        report still shows the row and why it did not run.
        """
        image = self.config.get("artifact", {}).get("image")
        branch = self.config.get("push", {}).get("on-branch")
        if not (image and branch):
            return self.skipped("push", "no [push] block", ctx)
        gate = _push_gate(ctx, branch)
        if gate:
            return self.skipped("push", gate, ctx)
        missing = [
            name for name in ("GITHUB_TOKEN", "GITHUB_SHA") if not ctx.env.get(name)
        ]
        if missing:
            return self._fragment(
                "push",
                ctx,
                CmdResult(rc=1, out="", duration_s=0.0),
                f"missing {', '.join(missing)}",
            )
        return self._publish(ctx, image)

    def _publish(self, ctx: RunContext, image: str) -> Fragment:
        host = docker.registry(image)
        login = docker.login(ctx, host, ctx.actor, ctx.env["GITHUB_TOKEN"])
        if not login.ok:
            return self._fragment(
                "push", ctx, login, f"login to {host or 'docker.io'} failed"
            )
        refs = [f"{image}:{ctx.sha[:7]}", f"{image}:latest"]
        result = self._ship(ctx, docker.local_tag(self.config), refs)
        result.duration_s = round(result.duration_s + login.duration_s, 2)
        if not result.ok:
            return self._fragment("push", ctx, result, "docker push failed")
        if ctx.dry_run:
            summary = f"dry run — logged in, would push `{refs[0]}`, `:latest`"
            return self._fragment("push", ctx, result, summary, status=Status.warning)
        digest = search(r"sha256:[0-9a-f]{64}", result.out, "")
        summary = f"pushed `{refs[0]}`, `:latest`"
        return self._fragment(
            "push", ctx, result, summary, metrics={"digest": digest} if digest else {}
        )

    def _ship(self, ctx: RunContext, source: str, refs: list[str]) -> CmdResult:
        """Tag and push each ref in turn, stopping at the first failure. The sha tag goes first so a
        failed `latest` still leaves an addressable image behind. A dry run tags but never pushes.
        """
        total = CmdResult(rc=0, out="", duration_s=0.0)
        for ref in refs:
            steps = [["docker", "tag", source, ref]]
            if not ctx.dry_run:
                steps.append(["docker", "push", ref])
            for step in steps:
                result = self._exec(step, ctx)
                total = CmdResult(
                    rc=result.rc,
                    out=total.out + result.out,
                    duration_s=round(total.duration_s + result.duration_s, 2),
                )
                if not result.ok:
                    return total
        return total

    def _audit_against_base(
        self,
        ctx: RunContext,
        result: CmdResult,
        head: list[Finding],
        strict_summary: Callable[[list[Finding]], str],
        base_findings: Callable[[str], list[Finding] | None],
    ) -> Fragment:
        """Gate an audit on what a pull request adds, not on everything that is known (#14).

        Advisory feeds are live, so a full audit fails every open PR the day any dependency gets
        a new advisory, and a PR that fixes one of two vulnerable packages can never go green.
        Both sides are audited in the same run, so a fresh advisory lands on both and counts as
        already there. Only head findings the base lacks fail; the rest stay visible as
        warnings. With no base ref, or one that cannot be audited, the audit stays strict.

        Findings match on package name + `rule` (the advisory), never version: moving between
        two vulnerable versions adds nothing.
        """
        head = _unique(head)
        if not head:
            # The caller has already decided this side ran cleanly; a tool error with no
            # findings is its to report.
            return self._fragment(
                "audit", ctx, result, "no known vulnerabilities", status=Status.success
            )
        ref = ctx.audit_base
        base = base_findings(ref) if ref else None
        if base is None:
            summary = strict_summary(head)
            if ref:
                summary += f" · could not read `{ref}` to compare"
            return self._fragment("audit", ctx, result, summary, head, Status.failure)

        known = {_advisory(finding) for finding in base}
        new = [finding for finding in head if _advisory(finding) not in known]
        old = [
            replace(
                finding,
                severity="warning",
                message=f"{finding.message} (already on `{ref}`)",
            )
            for finding in head
            if _advisory(finding) in known
        ]
        already = f"{len(old)} already on `{ref}`"
        if new:
            summary = f"{len(new)} new" + (f" · {already}" if old else "")
            return self._fragment(
                "audit", ctx, result, summary, new + old, Status.failure
            )
        return self._fragment(
            "audit", ctx, result, f"none new · {already}", old, Status.warning
        )

    def _show(self, ctx: RunContext, ref: str, name: str, into: Path) -> bool:
        """Copy one file as it is at `ref` into `into`. False (and why, on stdout) when git
        cannot produce it — the caller then falls back to the strict audit."""
        # In CI the checkout belongs to the runner's user, not the devcontainer's, and git
        # refuses an unowned repo unless told it is safe.
        shown = self._exec(
            ["git", "-c", "safe.directory=*", "show", f"{ref}:{name}"],
            ctx,
            echo=False,
            merge_stderr=False,
        )
        if not shown.ok:
            print(f"rbs: cannot read {name} at {ref}: {shown.err.strip()}")
            return False
        (into / name).write_text(shown.out, encoding="utf-8")
        return True

    def run_operation(self, operation: str, ctx: RunContext) -> Fragment:
        return getattr(self, operation.replace("-", "_"))(ctx)

    def _exec(
        self,
        cmd: list[str] | str,
        ctx: RunContext,
        echo: bool = True,
        merge_stderr: bool = True,
        env: dict | None = None,
        shell: bool = False,
    ) -> CmdResult:
        """Run a tool. `echo=False` for JSON invocations — the reporter prints the parsed
        findings instead, so logs stay readable rather than dumping a raw document.

        `env`/`shell` serve the commands that come from rbs.toml as a string: `integration-test`'s,
        which needs the stack's addresses in its environment, and `[build] pre-command`.
        """
        result = run(cmd, ctx.cwd, env=env, shell=shell, merge_stderr=merge_stderr)
        if echo and result.out.strip():
            print(result.out.rstrip("\n"))
        return result

    def _fragment(
        self,
        operation: str,
        ctx: RunContext,
        result: CmdResult,
        summary: str,
        findings: list[Finding] | None = None,
        status: Status | None = None,
        metrics: dict | None = None,
    ) -> Fragment:
        # `status` overrides the exit code for tools that report problems but still exit 0 —
        # `dotnet list package --vulnerable` is one.
        status = status or (Status.success if result.ok else Status.failure)
        return Fragment(
            engine=self.name,
            operation=operation,
            status=status,
            summary=summary,
            variant=ctx.variant,
            duration_s=result.duration_s,
            findings=findings or [],
            metrics=metrics or {},
        )


def _advisory(finding: Finding) -> tuple[str, str]:
    """(package, advisory) for an audit finding whose location is `name@version`. rsplit keeps
    a scoped npm name (`@scope/pkg@1.0`) whole."""
    return (finding.location.rsplit("@", 1)[0].lower(), finding.rule)


def _unique(findings: list[Finding]) -> list[Finding]:
    """One finding per (location, advisory): `dotnet list package` repeats a transitive
    package once per project and framework that pulls it in."""
    seen: dict[tuple[str, str], Finding] = {}
    for finding in findings:
        seen.setdefault((finding.location, finding.rule), finding)
    return list(seen.values())


def _push_gate(ctx: RunContext, branch: str) -> str:
    """Why `push` must not publish from here, or "" when it may.

    A dry run bypasses both gates on purpose: its whole point is to rehearse login and tagging
    from a feature branch or a laptop, and it never reaches the registry anyway.
    """
    if ctx.dry_run:
        return ""
    if not ctx.is_github:
        return "only in CI"
    if ctx.ref_name != branch:
        return f"only on push to `{branch}`"
    return ""


def _unready_reason(
    ctx: RunContext, name: str, container: str, topology: stack.Stack, timeout: int
) -> str:
    """Why a service never answered — the three cases read very differently to whoever is
    debugging, and "not ready after 180s" on a container that died in a second is a lie.
    """
    if name not in topology.urls:
        return "failed to start"
    if not docker.is_running(ctx, container):
        return "exited before becoming ready"
    return f"not ready after {timeout}s"
