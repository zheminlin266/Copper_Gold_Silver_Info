"""Collect, publish and verify one completed Beijing report week."""

from __future__ import annotations

import argparse
import base64
from datetime import date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from time import monotonic, sleep

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.run_scheduled_daily import (
    BEIJING, ROOT, REPOSITORY, SITE, TC_PATH, Page, Pending, TerminalPublicationError,
    codex_command, execute, fetch_page, normalize_csv, positive_seconds, scheduled_environment,
    tc_markers, workflow_ready,
)
from scripts.runtime_support import AlreadyRunning, exclusive_lock
from scripts.script_utils import atomic_write_json, atomic_write_text
from scripts.weekly_tc import tc_rows, update_tc

WEEKLY_DATA = Path("data/weekly")
WEEKLY_PROMPT = "Weekly_Task_Prompt.md"
GIT_NETWORK_RETRY_DELAYS = (2, 4, 8, 15)
_NON_TRANSIENT_GIT_ERRORS = (
    "authentication failed",
    "could not read username",
    "permission denied",
    "http 401",
    "http 403",
    "returned error: 401",
    "returned error: 403",
    "returned error: 404",
    "non-fast-forward",
    "[rejected]",
    "remote rejected",
    "pre-receive hook declined",
    "repository not found",
    "not a git repository",
)
_TRANSIENT_GIT_ERRORS = (
    "schannel:",
    "ssl/tls connection failed",
    "tls handshake",
    "ssl_connect",
    "ssl_read",
    "openssl ssl_",
    "gnutls",
    "unexpected eof",
    "early eof",
    "rpc failed",
    "unexpected disconnect",
    "connection was reset",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "recv failure",
    "send failure",
    "failed to connect",
    "couldn't connect",
    "could not connect",
    "proxy connect",
    "received http code 408",
    "received http code 502",
    "received http code 503",
    "received http code 504",
    "timed out",
    "timeout",
    "could not resolve host",
    "temporary failure in name resolution",
    "empty reply from server",
    "the remote end hung up unexpectedly",
    "http/2 stream",
    "http2 error",
    "curl 6",
    "curl 7",
    "curl 28",
    "curl 35",
    "curl 52",
    "curl 56",
    "returned error: 500",
    "returned error: 502",
    "returned error: 503",
    "returned error: 504",
    "returned error: 520",
    "returned error: 522",
    "returned error: 524",
)


def is_transient_git_network_error(error: BaseException) -> bool:
    if isinstance(error, TimeoutError):
        return True
    if not isinstance(error, RuntimeError):
        return False
    text = str(error).lower()
    if any(token in text for token in _NON_TRANSIENT_GIT_ERRORS):
        return False
    return any(token in text for token in _TRANSIENT_GIT_ERRORS)


def run_git_network(git, *arguments: str, log=None, heartbeat=None):
    total_attempts = len(GIT_NETWORK_RETRY_DELAYS) + 1
    for attempt in range(total_attempts):
        try:
            return git(*arguments)
        except (RuntimeError, TimeoutError) as error:
            if attempt >= len(GIT_NETWORK_RETRY_DELAYS) or not is_transient_git_network_error(error):
                raise
            delay = GIT_NETWORK_RETRY_DELAYS[attempt]
            verb = arguments[0] if arguments else "network"
            message = (
                f"Transient git {verb} failure "
                f"(attempt {attempt + 1}/{total_attempts}); retrying in {delay}s: {error}"
            )
            if log is not None:
                log.write(message + "\n")
                log.flush()
            if heartbeat is not None:
                heartbeat({"pending": message})
            sleep(delay)


def write_state(path: Path, state: dict) -> None:
    for attempt in range(4):
        try:
            atomic_write_json(path, state)
            return
        except PermissionError as error:
            # A Windows reader can briefly block replacement of the status file.
            if getattr(error, "winerror", None) not in (5, 32) or attempt == 3:
                raise
            sleep(0.25 * (attempt + 1))


def week_for_run(now: datetime) -> date:
    local = now.astimezone(BEIJING)
    monday = local.date() - timedelta(days=local.weekday())
    if local < datetime.combine(monday, time(8), BEIJING):
        monday -= timedelta(days=7)
    return monday - timedelta(days=7)


def require_clean_scope(git, allowed: set[str]) -> None:
    changes = set(git("diff", "--name-only").splitlines())
    changes.update(git("diff", "--cached", "--name-only").splitlines())
    changes.update(git("ls-files", "--others", "--exclude-standard").splitlines())
    if unexpected := changes - allowed:
        raise ValueError(f"Unexpected working-tree changes: {sorted(unexpected)}")


def sync_checkout(git, report_path: str, *, log=None, heartbeat=None) -> str:
    if git("rev-parse", "--abbrev-ref", "HEAD") != "HEAD":
        raise ValueError("Weekly publication requires the dedicated detached checkout")
    if git("config", "--get", "remote.origin.url") not in (
        f"https://github.com/{REPOSITORY}", f"https://github.com/{REPOSITORY}.git",
    ):
        raise ValueError("The checkout has an unexpected origin")
    allowed = {report_path, TC_PATH}
    require_clean_scope(git, allowed)
    run_git_network(
        git, "fetch", "origin", "refs/heads/main:refs/remotes/origin/main",
        log=log, heartbeat=heartbeat,
    )
    base = git("rev-parse", "origin/main")
    ahead = int(git("rev-list", "--count", "origin/main..HEAD"))
    if ahead:
        changed = set(git("diff", "--name-only", "origin/main", "HEAD").splitlines())
        if ahead != 1 or git("rev-parse", "HEAD^") != base or report_path not in changed or changed - allowed:
            raise ValueError("Unexpected or diverged local commit. Inspect the pending weekly publication.")
        require_clean_scope(git, set())
    else:
        git("merge", "--ff-only", "origin/main")
    return base


def verify_pages(report: dict, latest: str, legacy_date: str, tc_text: str, fetch, *, verified_routes: set[str] | None = None) -> None:
    weekly = f"/weekly/{report['week_start']}"
    daily = f"/daily/{legacy_date}"
    sections = ["铜矿重要事实", "综合供给影响", "黄金简讯"]
    sources = {
        source["url"]
        for fact in (*report["copper_events"], *report["gold_briefs"])
        for source in fact["sources"]
    }
    checks = [
        ("/", [latest, *sections], {f"/weekly/{latest}", "/archive"}),
        (weekly, [report["week_start"], report["week_end"], *sections], sources),
        ("/archive", ["历期周报", "历史日报"], {weekly, daily}),
        (daily, ["矿业供需信号"], {"/archive"}),
        ("/historical-tc", ["Historical TC", *tc_markers(tc_text)], set()),
    ]
    for route, markers, links in checks:
        if verified_routes is not None and route in verified_routes:
            continue
        page = Page(fetch(route))
        rendered = " ".join(" ".join(page.text).split())
        missing = [marker for marker in markers if marker not in rendered]
        if missing or links - page.links:
            raise Pending(f"Production {route} is missing text {missing} or links {sorted(links - page.links)}")
        if verified_routes is not None:
            verified_routes.add(route)


def verify_publication(
    report: dict, log, *, heartbeat, env, poll_timeout: float, pre_push_sha: str | None = None,
) -> str:
    deadline = monotonic() + poll_timeout
    local_tc = (ROOT / TC_PATH).read_text(encoding="utf-8-sig")
    report_path = f"{WEEKLY_DATA.as_posix()}/{report['week_start']}.json"
    latest = max(path.stem for path in (ROOT / WEEKLY_DATA).glob("????-??-??.json"))
    legacy = max(path.stem for path in (ROOT / "data").glob("????-??-??.json"))
    verified_content_shas: set[str] = set()
    verified_workflow_shas: set[str] = set()
    verified_routes_by_sha: dict[str, set[str]] = {}

    def remaining(cap: float = 120) -> float:
        budget = deadline - monotonic()
        if budget <= 0:
            raise TimeoutError("Weekly publication verification expired. Resume verification of the same week.")
        return min(budget, cap)

    def api(endpoint: str) -> dict:
        retry_delays = (2, 4, 8)
        for sub_attempt in range(len(retry_delays) + 1):
            try:
                raw = execute(
                    ["gh", "api", f"repos/{REPOSITORY}/{endpoint}"], log,
                    capture=True, heartbeat=heartbeat, timeout=remaining(35), env=env,
                )
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise Pending(f"GitHub API returned invalid JSON for {endpoint}: {error}") from error
                if not isinstance(payload, dict):
                    raise Pending(f"GitHub API returned non-object payload for {endpoint}")
                return payload
            except (Pending, TimeoutError) as error:
                if deadline - monotonic() <= 0:
                    raise TimeoutError("Weekly publication verification expired. Resume verification of the same week.") from error
                if "throttled" in str(error).lower() or sub_attempt >= len(retry_delays):
                    raise
                delay = min(retry_delays[sub_attempt], remaining(retry_delays[sub_attempt]))
                log.write(f"Transient GitHub API call ({endpoint}) retry {sub_attempt + 1}/{len(retry_delays)} in {delay:.1f}s: {error}\n")
                log.flush()
                heartbeat({"pending": str(error)})
                sleep(delay)

    def fetch_with_retry(url: str) -> str:
        retry_delays = (2, 4)
        for sub_attempt in range(len(retry_delays) + 1):
            try:
                return fetch_page(url, log, timeout=remaining(45), heartbeat=heartbeat, env=env)
            except (Pending, TimeoutError) as error:
                if deadline - monotonic() <= 0:
                    raise TimeoutError("Weekly publication verification expired. Resume verification of the same week.") from error
                if sub_attempt >= len(retry_delays):
                    raise
                delay = min(retry_delays[sub_attempt], remaining(retry_delays[sub_attempt]))
                log.write(f"Transient production fetch ({url}) retry {sub_attempt + 1}/{len(retry_delays)} in {delay:.1f}s: {error}\n")
                log.flush()
                heartbeat({"pending": str(error)})
                sleep(delay)

    attempt = 0
    while True:
        remaining()
        try:
            sha = api("commits/main").get("sha")
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ValueError("GitHub returned an invalid main SHA")
            if pre_push_sha is not None and sha == pre_push_sha:
                raise Pending(f"Remote main API still points to pre-push SHA {sha}; waiting for push propagation")
            if sha not in verified_content_shas:
                remote = api(f"contents/{report_path}?ref={sha}")
                remote_content = remote.get("content")
                if not isinstance(remote_content, str) or not remote_content.strip():
                    raise Pending(f"Remote {report_path} content missing at {sha}")
                if json.loads(base64.b64decode(remote_content)) != report:
                    raise TerminalPublicationError("Remote main does not contain this weekly report")
                tc = api(f"contents/{TC_PATH}?ref={sha}")
                tc_content = tc.get("content")
                if not isinstance(tc_content, str) or not tc_content.strip():
                    raise Pending(f"Remote {TC_PATH} content missing at {sha}")
                if normalize_csv(base64.b64decode(tc_content).decode("utf-8-sig")) != normalize_csv(local_tc):
                    raise TerminalPublicationError("Remote TC CSV differs from the checked-out TC CSV")
                verified_content_shas.add(sha)
            if sha not in verified_workflow_shas:
                runs = api(f"actions/workflows/validate.yml/runs?head_sha={sha}&branch=main&event=push&per_page=100")
                workflow_runs = runs.get("workflow_runs")
                if not isinstance(workflow_runs, list):
                    raise Pending(f"GitHub workflow runs response missing list for {sha}")
                workflow_ready(workflow_runs, sha)
                verified_workflow_shas.add(sha)
            route_cache = verified_routes_by_sha.setdefault(sha, set())
            verify_pages(
                report, latest, legacy, local_tc,
                lambda route: fetch_with_retry(f"{SITE}{route}?weekly_check={sha}"),
                verified_routes=route_cache,
            )
            if api("commits/main").get("sha") != sha:
                raise Pending("Remote main advanced during verification")
            return sha
        except (Pending, TimeoutError) as error:
            if deadline - monotonic() <= 0:
                raise TimeoutError("Weekly publication verification expired. Resume verification of the same week.") from error
            attempt += 1
            log.write(f"Publication pending ({attempt}): {error}\n")
            log.flush()
            heartbeat({"publication_attempt": attempt, "pending": str(error)})
            max_delay = 120 if "throttled" in str(error).lower() else 30
            delay = min(15 * (2 ** min(attempt - 1, 3)), max_delay)
            sleep(min(delay, remaining()))


def prepare_report(draft: dict, target: Path, week_start: date, command, run_dir: Path) -> tuple[dict, str]:
    if not isinstance(draft, dict) or draft.keys() != {"report", "tc", "tc_note"}:
        raise ValueError("The research draft must contain report, tc and tc_note")
    if not isinstance(draft["tc_note"], str) or not draft["tc_note"].strip():
        raise ValueError("The TC outcome requires a note")
    if not isinstance(draft["report"], dict):
        raise ValueError("The research draft report must be an object")
    report = {**draft["report"], "generated_at": datetime.now(BEIJING).isoformat(timespec="seconds")}
    staged = run_dir / target.name
    atomic_write_json(staged, report, overwrite=False)
    command(["node", "scripts/validate-content.mjs", "--weekly", str(staged)])
    tc_path = ROOT / TC_PATH
    original_tc = tc_path.read_bytes().decode("utf-8")
    tc, status = update_tc(original_tc, draft["tc"], week_start)
    if target.exists():
        existing = json.loads(target.read_text(encoding="utf-8"))
        if {**existing, "generated_at": report["generated_at"]} != report:
            raise ValueError("The existing weekly report differs from its draft")
        report = existing
    else:
        atomic_write_json(target, report, overwrite=False)
    if status == "updated":
        atomic_write_text(tc_path, tc, overwrite=True)
    return report, status


def publish(git, command, base: str, report_path: str, week: date, tc_observation, *, log=None, heartbeat=None) -> None:
    tc_path = ROOT / TC_PATH
    original = git("show", f"{base}:{TC_PATH}")
    expected, status = update_tc(original, tc_observation, week)
    if tc_rows(tc_path.read_text(encoding="utf-8-sig")) != tc_rows(expected):
        raise ValueError("The TC CSV differs from the authorized single-row append")
    paths = [report_path]
    if status == "updated":
        paths.append(TC_PATH)
    require_clean_scope(git, set(paths))
    inputs = {name: (ROOT / name).read_bytes() for name in paths}
    npm = "npm.cmd" if os.name == "nt" else "npm"
    command([npm, "run", "typecheck"])
    command([sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"])
    command([npm, "test"])
    command([npm, "run", "build"])  # prebuild validates all content.
    require_clean_scope(git, set(paths))
    if any((ROOT / name).read_bytes() != expected for name, expected in inputs.items()):
        raise ValueError("A weekly publication input changed during validation")
    if git("rev-parse", "HEAD") == base:
        git("add", "--", *paths)
        if set(git("diff", "--cached", "--name-only").splitlines()) != set(paths):
            raise ValueError("Staged files differ from the weekly publication scope")
        git("commit", "-m", f"Add {week} copper supply weekly report")
    if set(git("diff", "--name-only", base, "HEAD").splitlines()) != set(paths):
        raise ValueError("The weekly commit contains unexpected files")
    require_clean_scope(git, set())
    run_git_network(git, "push", "origin", "HEAD:refs/heads/main", log=log, heartbeat=heartbeat)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Show the frozen collection window")
    modes.add_argument("--verify-only", action="store_true", help="Check a published week without collecting or pushing")
    parser.add_argument("--week-start", type=date.fromisoformat, help="Monday of a completed report week")
    parser.add_argument("--codex-sandbox", choices=("workspace-write", "danger-full-access"), default="workspace-write")
    parser.add_argument("--poll-timeout", type=positive_seconds, default=1800)
    args = parser.parse_args(argv)
    now = datetime.now(BEIJING)
    week = args.week_start or week_for_run(now)
    week_end = week + timedelta(days=6)
    if week.weekday() != 0 or week_end >= now.date():
        parser.error("week-start must be a Monday of a completed Beijing report week")
    report_path = (WEEKLY_DATA / f"{week}.json").as_posix()
    window = {"week_start": str(week), "week_end": str(week_end), "timezone": "Asia/Shanghai"}
    if args.dry_run:
        print(json.dumps({**window, "target": report_path}))
        return 0

    lock = ROOT / ".runtime/locks/scheduled-weekly.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    target = ROOT / report_path
    week_dir = ROOT / ".runtime/weekly" / str(week)
    try:
        with exclusive_lock(lock):
            run_dir = week_dir / f"{now:%Y%m%dT%H%M%S%f}-{os.getpid()}"
            run_dir.mkdir(parents=True)
            state_file = week_dir / "state.json"
            state = {**window, "status": "running", "started_at": now.isoformat(), "run_dir": str(run_dir)}

            def heartbeat(info):
                state["heartbeat"] = {"at": datetime.now(BEIJING).isoformat(), **info}
                write_state(state_file, state)

            heartbeat({})
            env = scheduled_environment()
            with (run_dir / "wrapper.log").open("w", encoding="utf-8") as log:
                def command(arguments, timeout=1800):
                    return execute(arguments, log, capture=True, timeout=timeout, heartbeat=heartbeat, env=env)

                def git(*arguments):
                    timeout = 120 if arguments and arguments[0] in {"fetch", "push"} else 1800
                    return command(["git", *arguments], timeout=timeout)

                try:
                    pre_push_sha = None
                    if not args.verify_only:
                        base = sync_checkout(git, report_path, log=log, heartbeat=heartbeat)
                        if not git("ls-tree", "--name-only", base, "--", report_path):
                            draft_path = week_dir / "draft.json"
                            if not draft_path.is_file():
                                require_clean_scope(git, set())
                                if target.exists():
                                    raise ValueError("An existing weekly report has no matching saved draft")
                                snapshot = run_dir / WEEKLY_PROMPT
                                snapshot.write_bytes((ROOT / WEEKLY_PROMPT).read_bytes())
                                state["prompt_sha256"] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
                                # A partially written draft remains in the attempt directory after failure.
                                attempt = run_dir / "draft.json"
                                prompt = (
                                    f"Use Beijing week {week} through {week_end}. Read {snapshot} as UTF-8. "
                                    f"Write only the researched JSON draft to {attempt}. Do not publish."
                                )
                                ai_command = codex_command(prompt, run_dir, sandbox_mode=args.codex_sandbox)
                                if "--add-dir" in ai_command:
                                    git_access = ai_command.index("--add-dir")
                                    del ai_command[git_access:git_access + 2]  # The child only needs the draft directory.
                                command(ai_command, timeout=10800)
                                require_clean_scope(git, set())
                                atomic_write_json(draft_path, json.loads(attempt.read_text(encoding="utf-8-sig")),
                                                  overwrite=False)
                            draft = json.loads(draft_path.read_text(encoding="utf-8"))
                            _, state["tc_status"] = prepare_report(draft, target, week, command, run_dir)
                            state["tc_note"] = draft["tc_note"]
                            heartbeat({})
                            publish(
                                git, command, base, report_path, week, draft["tc"],
                                log=log, heartbeat=heartbeat,
                            )
                            pre_push_sha = base
                    command(["node", "scripts/validate-content.mjs", "--weekly", str(target)])
                    report = json.loads(target.read_text(encoding="utf-8"))
                    state["tc_status"] = state.get("tc_status", update_tc(
                        (ROOT / TC_PATH).read_text(encoding="utf-8-sig"), None, week,
                    )[1])
                    report_hash = hashlib.sha256(target.read_bytes()).hexdigest()
                    tc_hash = hashlib.sha256((ROOT / TC_PATH).read_bytes()).hexdigest()
                    sha = verify_publication(
                        report, log, heartbeat=heartbeat, env=env,
                        poll_timeout=args.poll_timeout, pre_push_sha=pre_push_sha,
                    )
                    if (report_hash != hashlib.sha256(target.read_bytes()).hexdigest()
                            or tc_hash != hashlib.sha256((ROOT / TC_PATH).read_bytes()).hexdigest()):
                        raise ValueError("Report or TC data changed during verification")
                    state.update(status="success", verified_main_sha=sha, report_sha256=report_hash, tc_sha256=tc_hash)
                    print(json.dumps(state, ensure_ascii=False))
                    return 0
                except Exception as error:
                    state.update(status="failed", error=str(error))
                    print(str(error), file=sys.stderr)
                    return 1
                finally:
                    state["finished_at"] = datetime.now(BEIJING).isoformat()
                    write_state(state_file, state)
    except (AlreadyRunning, OSError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
