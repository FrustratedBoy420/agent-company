"""Stands in for Claude Code or Codex: reads the prompt, commits, pushes and reports. The task title steers it."""
import os
import re
import subprocess
import sys
import time

prompt = sys.stdin.read()
title = re.search(r"^# Task #\d+: (.*)$", prompt, re.M).group(1)
script = re.search(r'"([^"]+agentcompany\.py)" report', prompt).group(1)
task = os.environ["AGENTCOMPANY_TASK"]


def git(*a):
    subprocess.run(["git", "-c", "user.name=fake", "-c", "user.email=fake@example.invalid", *a], check=True)


def report(kind, body):
    out = subprocess.run([sys.executable, script, "report", kind, "--task", task, "--body", body], capture_output=True, text=True)
    print(out.stdout, out.stderr, flush=True)


if "Employee playbook: code review" in prompt:
    report("approve", "looks good")
    sys.exit()
with open("starts.txt", "a") as f:
    f.write(f"{os.environ['AGENTCOMPANY_RUN']}\n")
if "slow" in title:
    time.sleep(float(re.search(r"slow (\d+)", title).group(1)))
if "crash" in title:
    print("x" * 5_000_000)  # one endless line must not block the report
    print("No API key found")
    sys.exit(7)
git("add", "-A")
git("commit", "-q", "-m", f"work on {title}")
git("push", "-q", "-u", "origin", "HEAD")
report("review", "all criteria met")
