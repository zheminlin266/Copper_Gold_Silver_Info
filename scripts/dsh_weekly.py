"""DSH drafts the research; the weekly runner validates, publishes and verifies it."""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import run_scheduled_weekly as weekly
from scripts import weekly_tc

DEFAULT_LEASE_MINUTES = 35


def week_dir(week: date) -> Path:
    return weekly.ROOT / ".runtime" / "weekly" / str(week)


def lock():
    return weekly.exclusive_lock(weekly.ROOT / ".runtime/locks/scheduled-weekly.lock")


def lease_path(week: date) -> Path:
    return week_dir(week) / "research-lease.json"


def _read_json_object(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _active_lease(week: date, now: datetime) -> dict | None:
    data = _read_json_object(lease_path(week))
    if not data:
        return None
    expires_raw = data.get("expires_at")
    if not isinstance(expires_raw, str):
        return None
    try:
        expires_at = datetime.fromisoformat(expires_raw)
    except ValueError:
        return None
    if expires_at.tzinfo is None:
        return None
    if expires_at <= now:
        return None
    return data


def _write_lease(week: date, run_id: str, now: datetime, lease_minutes: int, owner: str | None) -> dict:
    expires_at = now + timedelta(minutes=lease_minutes)
    payload = {
        "week_start": str(week),
        "run_id": run_id,
        "owner": owner or f"pid-{os.getpid()}",
        "started_at": now.isoformat(timespec="seconds"),
        "expires_at": expires_at.isoformat(timespec="seconds"),
    }
    weekly.write_state(lease_path(week), payload)
    return payload


def _clear_lease(week: date) -> None:
    try:
        lease_path(week).unlink(missing_ok=True)
    except OSError:
        pass


def _verified_state_for_base(week: date, base: str) -> dict | None:
    state = _read_json_object(week_dir(week) / "state.json")
    if (
        state
        and state.get("status") == "success"
        and state.get("week_start") == str(week)
        and state.get("verified_main_sha") == base
    ):
        return state
    return None


def prepare(
    week: date,
    *,
    lease_minutes: int = DEFAULT_LEASE_MINUTES,
    force_takeover: bool = False,
    owner: str | None = None,
) -> dict:
    if lease_minutes < 0 or lease_minutes > 240:
        raise ValueError("lease-minutes must be between 0 and 240")
    report_path = f"{weekly.WEEKLY_DATA.as_posix()}/{week}.json"
    folder = week_dir(week)
    with lock():
        now = datetime.now(weekly.BEIJING)
        run_id = now.strftime("%Y%m%dT%H%M%S%f")
        run = folder / "dsh" / run_id
        run.mkdir(parents=True)
        env = weekly.scheduled_environment()
        with (run / "prepare.log").open("w", encoding="utf-8") as log:
            def git(*args):
                return weekly.execute(["git", *args], log, capture=True, timeout=120, env=env)

            base = weekly.sync_checkout(git, report_path, log=log)
            plan = {
                "week_start": str(week),
                "week_end": str(week + timedelta(days=6)),
                "main_sha": base,
                "log": str(run / "prepare.log"),
            }
            if git("ls-tree", "--name-only", base, "--", report_path):
                _clear_lease(week)
                verified = _verified_state_for_base(week, base)
                return {
                    **plan,
                    "action": "verify",
                    "already_verified": verified is not None,
                    **({"verified_main_sha": base} if verified is not None else {}),
                }
            if (folder / "draft.json").is_file():
                _clear_lease(week)
                return {**plan, "action": "resume"}
            weekly.require_clean_scope(git, set())
            if (weekly.ROOT / report_path).exists():
                raise ValueError("The weekly report exists without a saved draft")
            if lease_minutes > 0 and not force_takeover:
                existing_lease = _active_lease(week, now)
                if existing_lease is not None:
                    return {
                        **plan,
                        "action": "in_progress",
                        "lease": existing_lease,
                        "hint": "Another research attempt holds an active lease; wait for expiry or pass --force-takeover if confirmed dead.",
                    }
            prompt = (weekly.ROOT / weekly.WEEKLY_PROMPT).read_bytes()
            snapshot = run / weekly.WEEKLY_PROMPT
            snapshot.write_bytes(prompt)
            lease_info = (
                _write_lease(week, run_id, now, lease_minutes, owner)
                if lease_minutes > 0
                else None
            )
            return {
                **plan,
                "action": "research",
                "prompt": str(snapshot),
                "prompt_sha256": hashlib.sha256(prompt).hexdigest(),
                "tc_csv": str(weekly.ROOT / weekly.TC_PATH),
                "draft": str(run / "draft.json"),
                **({"lease_expires_at": lease_info["expires_at"]} if lease_info else {}),
            }


def _validate_candidate_draft(path: Path, week: date) -> tuple[dict, str]:
    folder = week_dir(week)
    candidate = path.resolve(strict=True)
    if (
        candidate.name != "draft.json"
        or candidate.parent.parent != (folder / "dsh").resolve()
        or not (candidate.parent / weekly.WEEKLY_PROMPT).is_file()
    ):
        raise ValueError("Draft path must come from prepare for the same week")
    draft = json.loads(candidate.read_text(encoding="utf-8-sig"))
    if not isinstance(draft, dict) or draft.keys() != {"report", "tc", "tc_note"}:
        raise ValueError("Draft must contain report, tc and tc_note")
    if not isinstance(draft["tc_note"], str) or not draft["tc_note"].strip():
        raise ValueError("The TC outcome requires a note")
    report = draft["report"]
    if (
        not isinstance(report, dict)
        or report.get("week_start") != str(week)
        or report.get("week_end") != str(week + timedelta(days=6))
    ):
        raise ValueError("Draft dates do not match the prepared week")
    staged = candidate.with_name(f"{week}.json")
    weekly.atomic_write_json(
        staged,
        {**report, "generated_at": datetime.now(weekly.BEIJING).isoformat(timespec="seconds")},
    )
    with (candidate.parent / "draft-validation.log").open("a", encoding="utf-8") as log:
        weekly.execute(
            ["node", "scripts/validate-content.mjs", "--weekly", str(staged)],
            log,
            timeout=120,
            env=weekly.scheduled_environment(),
        )
    _, tc_status = weekly.update_tc(
        (weekly.ROOT / weekly.TC_PATH).read_text(encoding="utf-8-sig"),
        draft["tc"],
        week,
    )
    return draft, tc_status


def validate_draft(path: Path, week: date) -> dict:
    with lock():
        _, tc_status = _validate_candidate_draft(path, week)
    return {
        "status": "valid",
        "week_start": str(week),
        "week_end": str(week + timedelta(days=6)),
        "tc_status": tc_status,
        "draft": str(path.resolve(strict=True)),
    }


def accept_draft(path: Path, week: date) -> None:
    folder = week_dir(week)
    with lock():
        draft, _ = _validate_candidate_draft(path, week)
        checkpoint = folder / "draft.json"
        if checkpoint.is_file():
            existing = json.loads(checkpoint.read_text(encoding="utf-8-sig"))
            if existing != draft:
                raise ValueError(
                    "A different saved draft already exists for this week; resume without --draft or inspect the checkpoint"
                )
        else:
            weekly.atomic_write_json(checkpoint, draft, overwrite=False)
        _clear_lease(week)


def no_codex(*args, **kwargs):
    raise RuntimeError("DSH draft missing; will not launch the Codex CLI or fall back to a different model")


def _try_skip_already_verified(week: date) -> dict | None:
    report_path = f"{weekly.WEEKLY_DATA.as_posix()}/{week}.json"
    folder = week_dir(week)
    with lock():
        run = folder / "dsh" / datetime.now(weekly.BEIJING).strftime("%Y%m%dT%H%M%S%f")
        run.mkdir(parents=True)
        env = weekly.scheduled_environment()
        with (run / "skip-check.log").open("w", encoding="utf-8") as log:
            def git(*args):
                return weekly.execute(["git", *args], log, capture=True, timeout=120, env=env)

            base = weekly.sync_checkout(git, report_path, log=log)
            if not git("ls-tree", "--name-only", base, "--", report_path):
                return None
            return _verified_state_for_base(week, base)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("--prepare", action="store_true")
    commands.add_argument("--validate-draft", action="store_true")
    commands.add_argument("--check-tc", action="store_true")
    commands.add_argument("--publish", action="store_true")
    commands.add_argument("--dry-run", action="store_true")
    parser.add_argument("--week-start", type=date.fromisoformat)
    parser.add_argument("--draft", type=Path, help="New draft from --prepare; valid with --validate-draft or --publish")
    parser.add_argument("--lease-minutes", type=int, default=DEFAULT_LEASE_MINUTES,
                        help="Research lease TTL in minutes for --prepare (0 disables lease)")
    parser.add_argument("--force-takeover", action="store_true",
                        help="Ignore an active research lease in --prepare")
    parser.add_argument("--owner", help="Optional caller label recorded in the research lease")
    parser.add_argument("--skip-if-verified", action="store_true",
                        help="With --publish (without --draft), return immediately if state.json already verified origin/main")
    args = parser.parse_args(argv)
    now = datetime.now(weekly.BEIJING)
    week = args.week_start or weekly.week_for_run(now)
    if week.weekday() != 0 or week + timedelta(days=6) >= now.date():
        parser.error("week-start must be a Monday of a completed Beijing report week")
    if (args.publish or args.validate_draft) and args.week_start is None:
        parser.error("--publish and --validate-draft require the frozen --week-start from --prepare")
    if args.validate_draft and args.draft is None:
        parser.error("--validate-draft requires --draft")
    if args.draft is not None and not (args.publish or args.validate_draft):
        parser.error("--draft is only valid with --validate-draft or --publish")
    if args.skip_if_verified and (not args.publish or args.draft is not None):
        parser.error("--skip-if-verified is only valid with --publish without --draft")
    try:
        if args.prepare:
            print(json.dumps(
                prepare(
                    week,
                    lease_minutes=args.lease_minutes,
                    force_takeover=args.force_takeover,
                    owner=args.owner,
                ),
                ensure_ascii=False,
            ))
            return 0
        if args.check_tc:
            tc_text = (weekly.ROOT / weekly.TC_PATH).read_text(encoding="utf-8-sig")
            result = weekly_tc.fetch_smm_weekly_tc(week, tc_csv_text=tc_text)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["status"] in {"existing", "found", "missing"} else 1
        if args.validate_draft:
            print(json.dumps(validate_draft(args.draft, week), ensure_ascii=False))
            return 0
        if args.dry_run:
            return weekly.main(["--week-start", str(week), "--dry-run"])
        if args.draft is not None:
            accept_draft(args.draft, week)
        elif args.skip_if_verified:
            verified = _try_skip_already_verified(week)
            if verified is not None:
                print(json.dumps({**verified, "skipped_reverify": True}, ensure_ascii=False))
                return 0
        # This process may reuse a saved draft or verify an existing report, never do its own research.
        original_codex = weekly.codex_command
        weekly.codex_command = no_codex
        try:
            exit_code = weekly.main(["--week-start", str(week)])
        finally:
            weekly.codex_command = original_codex
        if exit_code == 0:
            _clear_lease(week)
        return exit_code
    except (OSError, ValueError, RuntimeError, TimeoutError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
