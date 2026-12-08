"""Fail when secret material is tracked (or staged) in Git.

    python scripts/check_repo_secrets.py            # scan every tracked file
    python scripts/check_repo_secrets.py --staged   # scan the staged index (pre-commit)

Reports file:line and the rule name only. Matched values are never printed.
Exit status 1 when anything is found.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

ALLOWED_ENV_SUFFIXES = (".example", ".template", ".sample")
FORBIDDEN_NAME_RULES = (
    ("env file", re.compile(r"(^|/)\.env($|\.)|(^|/)[^/]*\.env$", re.I)),
    ("archive", re.compile(r"\.(zip|7z|rar|tar|tgz|tar\.gz)$", re.I)),
    ("private key file", re.compile(r"\.(pem|key|p12|pfx|ppk)$|(^|/)id_(rsa|ed25519|ecdsa)$", re.I)),
)
CONTENT_RULES = (
    ("private key block", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Razorpay live key", re.compile(r"\brzp_live_[A-Za-z0-9]{10,}")),
    ("Stripe live key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Google OAuth client secret", re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}")),
    ("Telegram bot token", re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{33}\b")),
)
SKIP_CONTENT_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".pdf", ".woff", ".woff2", ".ttf", ".lock", ".pyc", ".svg")


def _repo_root() -> Path:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=True)
    return Path(out.stdout.strip())


def _files(root: Path, staged: bool) -> list[str]:
    cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"] if staged else ["git", "ls-files"]
    out = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True)
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def _content(root: Path, path: str, staged: bool) -> str | None:
    if path.lower().endswith(SKIP_CONTENT_SUFFIXES):
        return None
    try:
        if staged:
            raw = subprocess.run(["git", "show", f":{path}"], cwd=root, capture_output=True, check=True).stdout
        else:
            full = root / path
            if not full.is_file() or full.stat().st_size > 2_000_000:
                return None
            raw = full.read_bytes()
    except Exception:
        return None
    if b"\x00" in raw[:4096]:
        return None
    return raw.decode("utf-8", errors="ignore")


def find_problems(root: Path | None = None, staged: bool = False) -> list[str]:
    root = root or _repo_root()
    problems: list[str] = []
    for path in _files(root, staged):
        name = PurePosixPath(path).name.lower()
        allowed_template = name.endswith(ALLOWED_ENV_SUFFIXES) or name.endswith(".pub")
        for rule, pattern in FORBIDDEN_NAME_RULES:
            if pattern.search(path) and not allowed_template:
                problems.append(f"{path}: tracked {rule}")
        text = _content(root, path, staged)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for rule, pattern in CONTENT_RULES:
                if pattern.search(line):
                    problems.append(f"{path}:{lineno}: {rule}")
    return problems


def main(argv: list[str]) -> int:
    problems = find_problems(staged="--staged" in argv)
    for problem in problems:
        print(problem)
    if problems:
        print(f"{len(problems)} secret finding(s). Remove them from Git and rotate the exposed values.", file=sys.stderr)
        return 1
    print("No tracked secrets found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
