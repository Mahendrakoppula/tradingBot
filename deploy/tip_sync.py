"""Ship a local tip pull to the box, load it and score it.

Runs on the machine that holds the Telegram session. It carries the WORKING
TREE's trading_bot package with it, so the pipeline works whether or not the
feature branch has been merged and deployed - nothing on the box is modified.

    python deploy/tip_sync.py ~/.tipreader/tip_messages.jsonl

S3 is transport only: both objects are deleted when the load finishes, and so
is the box's copy. The raw pull is a verbatim copy of a private channel and
should not sit in a bucket.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

# On Windows the AWS CLI is a .cmd shim, and CreateProcess will not resolve it
# from a bare "aws" without a shell. Resolve it once, explicitly, rather than
# running these commands through a shell.
AWS = shutil.which("aws")

REGION = "ap-south-1"
INSTANCE = "i-06969cf3d7051f28e"
BUCKET = "trading-bot-deploy-396913392704"
PREFIX = f"s3://{BUCKET}/trading-bot/tips"
REPO = pathlib.Path(__file__).resolve().parent.parent


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw)


def package_code(dest: pathlib.Path) -> pathlib.Path:
    """Tar the working tree's trading_bot package."""
    out = dest / "tipcode.tar.gz"
    with tarfile.open(out, "w:gz") as tf:
        for p in sorted((REPO / "trading_bot").rglob("*.py")):
            tf.add(p, arcname=str(p.relative_to(REPO)))
    return out


def ssm_script(load_file: str) -> list[str]:
    runner = ("sudo -u tradingbot env PYTHONPATH=/tmp/tipsync "
              'TECH_DATABASE_URL="$TECH_DATABASE_URL" '
              "/opt/trading-bot/.venv/bin/python -m trading_bot.external_cli")
    return [
        "set -euo pipefail",
        f"B={PREFIX}",
        "rm -rf /tmp/tipsync && mkdir -p /tmp/tipsync && cd /tmp/tipsync",
        "aws s3 cp $B/tipcode.tar.gz . --only-show-errors && tar xzf tipcode.tar.gz",
        f"aws s3 cp $B/{load_file} . --only-show-errors",
        "rm -f tipcode.tar.gz && chmod -R a+rX /tmp/tipsync",
        'export TECH_DATABASE_URL="$(grep -m1 \'^TECH_DATABASE_URL=\' '
        "/opt/trading-bot/.env | cut -d= -f2-)\"",
        'test -n "$TECH_DATABASE_URL" || { echo "no TECH_DATABASE_URL in .env"; exit 1; }',
        "echo '--- load ---'",
        f"{runner} load --in /tmp/tipsync/{load_file}",
        "echo '--- score ---'",
        f"{runner} score --limit 1000 | tail -20",
        # The blind book: take every tip at face value and total it in rupees.
        # Separate table, separate ledger, no gates - see external/paper.py.
        # Every tip, under every stop: the channel's own posted level, one
        # derived from the target (the control), and one off the underlying's
        # structure. Same entries, same costs - only the stop differs.
        "echo '--- papertrade (blind, every tip, every stop) ---'",
        f"{runner} papertrade --limit 1000 --stop-source all",
        "echo '--- book ---'",
        f"{runner} book | tail -40",
        # The verbatim channel copy does not stay on the box.
        "rm -rf /tmp/tipsync",
        "echo '--- done ---'",
    ]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tip_sync")
    ap.add_argument("jsonl", help="file written by external_cli pull")
    ap.add_argument("--keep-s3", action="store_true",
                    help="leave the uploaded objects in place (debugging only)")
    args = ap.parse_args(argv)

    if AWS is None:
        print("aws CLI not found on PATH", file=sys.stderr)
        return 2

    src = pathlib.Path(args.jsonl).expanduser()
    if not src.is_file():
        print(f"no such file: {src}", file=sys.stderr)
        return 2
    lines = sum(1 for ln in src.open(encoding="utf-8") if ln.strip())
    if lines == 0:
        print("pull is empty - nothing to sync")
        return 0
    name = src.name

    with tempfile.TemporaryDirectory() as tmp:
        code = package_code(pathlib.Path(tmp))
        print(f"uploading {lines} message(s) and {code.stat().st_size // 1024} KB of code")
        run([AWS, "s3", "cp", str(code), f"{PREFIX}/tipcode.tar.gz", "--only-show-errors"])
        run([AWS, "s3", "cp", str(src), f"{PREFIX}/{name}", "--only-show-errors"])

        doc = {"InstanceIds": [INSTANCE], "DocumentName": "AWS-RunShellScript",
               "Comment": "tip daily load and score", "TimeoutSeconds": 900,
               "Parameters": {"commands": ssm_script(name), "executionTimeout": ["900"]}}
        doc_path = pathlib.Path(tmp) / "ssm.json"
        doc_path.write_text(json.dumps(doc), encoding="utf-8")
        cid = run([AWS, "ssm", "send-command", "--region", REGION,
                   "--cli-input-json", f"file://{doc_path}",
                   "--query", "Command.CommandId", "--output", "text"]).stdout.strip()
        print(f"ssm command {cid}")

        status, out, err = "Pending", "", ""
        for _ in range(60):
            got = run([AWS, "ssm", "get-command-invocation", "--region", REGION,
                       "--command-id", cid, "--instance-id", INSTANCE,
                       "--query", "{s:Status,o:StandardOutputContent,e:StandardErrorContent}",
                       "--output", "json"]).stdout
            d = json.loads(got)
            status, out, err = d["s"], d["o"] or "", d["e"] or ""
            if status not in ("Pending", "InProgress", "Delayed"):
                break
            time.sleep(10)

        if not args.keep_s3:
            for key in (f"{PREFIX}/{name}", f"{PREFIX}/tipcode.tar.gz"):
                run([AWS, "s3", "rm", key])
            print("removed the uploaded copies from S3")

    print(f"--- {status} ---")
    print(out.strip())
    if err.strip():
        print("stderr:", err.strip(), file=sys.stderr)
    return 0 if status == "Success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
