"""Feed qualified Git/Batch receipts to the running 18767 evolution service."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request
from uuid import uuid4

try:
    from evolution_client import DEFAULT_BASE, FailLoud, load_token, loopback_base, opener
except ImportError:
    from tools.evolution_client import DEFAULT_BASE, FailLoud, load_token, loopback_base, opener

PREFIX = "/v2/admin/evolution"
COMMIT_KINDS = {"milestone", "architecture", "fleet_baseline", "critical_fix"}


def _git(repo, *args, input=None):
    try:
        return subprocess.run(["git", "--no-pager", "-C", str(repo), *args], input=input, capture_output=True,
                              encoding="utf-8", check=True, timeout=15).stdout
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise FailLoud("GIT_READ_FAILED", "Git metadata could not be read in the specified checkout.") from exc


def _commit(args):
    if not re.fullmatch(r"(?:HEAD|[a-fA-F0-9]{7,64})", args.rev):
        raise FailLoud("INVALID_COMMIT", "Pass HEAD or a commit SHA.")
    sha, at, subject, body = _git(args.repo, "show", "-s", "--no-notes", "--no-show-signature", "--encoding=UTF-8",
                                "--format=%H%x00%cI%x00%s%x00%b", args.rev, "--").split("\x00", 3)
    trailers = {}
    message = subject + "\n\n" + body
    for line in _git(args.repo, "interpret-trailers", "--parse", input=message).splitlines():
        name, _, value = line.partition(":")
        trailers.setdefault(name.lower(), []).append(value.strip())
    kinds = trailers.get("chronicle", [])
    if len(kinds) > 1 or (kinds and kinds[0] not in COMMIT_KINDS):
        raise FailLoud("INVALID_CHRONICLE_TRAILER", "Use one Chronicle trailer with a supported milestone kind.")
    major = re.match(r"^[a-z]+(?:\([\w./-]+\))?!:", subject, re.I) or re.search(r"^BREAKING CHANGE:", body, re.M)
    if not kinds and not major:
        return None
    changes = _git(args.repo, "diff-tree", "--root", "--first-parent", "--no-commit-id", "--name-only", "-r", "-z", sha, "--")
    areas = sorted({item.split("/")[0] if "/" in item else "根目录" for item in changes.split("\x00") if item})
    return {
        "event_id": "git:" + sha,
        "kind": kinds[0] if kinds else "architecture",
        "occurred_at": at,
        "phase": (trailers.get("batch") or ["关键提交"])[0],
        "summary": subject[:300],
        "decision": (trailers.get("decision") or ["根据提交的里程碑标记采录。"])[0],
        "scope": (trailers.get("impact") or areas or ["版本历史"])[:8],
        "evidence": [{"label": "Git " + sha, "href": args.evidence_url or "/?chronicle"}],
    }


def _json_post(base, path, payload, token):
    request = Request(base + PREFIX + path, method="POST",
                      data=json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8"),
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                               "Accept": "application/json"})
    try:
        reply = opener().open(request, timeout=30)
    except HTTPError as error:
        reply = error
    except (URLError, OSError, TimeoutError) as exc:
        raise FailLoud("EVOLUTION_UNREACHABLE", type(exc).__name__) from exc
    with reply:
        try:
            result = json.load(reply)
        except ValueError as exc:
            raise FailLoud("EVOLUTION_INVALID_RESPONSE", f"HTTP {reply.code}") from exc
        return reply.code, result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=os.environ.get("JJH_PLATFORM_BASE") or DEFAULT_BASE)
    commands = parser.add_subparsers(dest="command", required=True)
    record = commands.add_parser("event", help="submit a milestone, batch or inspection JSON receipt")
    record.add_argument("--file", type=Path, required=True)
    commit = commands.add_parser("commit", help="post-commit hook adapter")
    commit.add_argument("--repo", type=Path, default=Path.cwd())
    commit.add_argument("--rev", default="HEAD")
    commit.add_argument("--evidence-url")
    commands.add_parser("recompute", help="run a local read-only inspection and refresh the radar")
    job = commands.add_parser("request", help="request a named action; system writes return HTTP 403")
    job.add_argument("action_id")
    job.add_argument("--request-id")
    args = parser.parse_args(argv)

    try:
        if args.command == "commit":
            data = _commit(args)
            if data is None:
                print(json.dumps({"ok": True, "recorded": False, "reason": "ROUTINE_COMMIT"}, ensure_ascii=False))
                return 0
            path = "/events"
        elif args.command == "event":
            if args.file.stat().st_size > 16384:
                raise FailLoud("EVOLUTION_EVENT_TOO_LARGE")
            data = json.loads(args.file.read_text(encoding="utf-8-sig"))
            path = "/events"
        elif args.command == "request":
            path = "/jobs"
            data = {"action_id": args.action_id, "request_id": args.request_id or "cli:" + uuid4().hex}
        else:
            path, data = "/recompute", {}
        status, result = _json_post(loopback_base(args.base), path, data, load_token())
        print(json.dumps({"http": status, **result}, ensure_ascii=False, indent=2))
        if status == 403 and result.get("error") == "EVOLUTION_APPROVAL_REQUIRED":
            return 3
        return 0 if status < 400 else 1
    except (FailLoud, OSError, ValueError, TypeError) as exc:
        code = exc.code if isinstance(exc, FailLoud) else "EVOLUTION_INPUT_FAILED"
        print(json.dumps({"ok": False, "error": code, "detail": str(exc)[:300]}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
