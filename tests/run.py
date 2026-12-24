"""Run all tests, each class in its own process, several at a time. About half a minute."""
import ast
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
only = sys.argv[1:]
jobs = [f"{f.stem}.{c.name}" for f in sorted(HERE.glob("test_*.py")) for c in ast.parse(f.read_text(encoding="utf-8")).body
        if isinstance(c, ast.ClassDef) and any(getattr(m, "name", "").startswith("test_") for m in c.body)]
jobs = [j for j in jobs if not only or any(o in j for o in only)]
jobs.sort(key=lambda j: "e2e" not in j)  # the long ones first


def run(job: str) -> tuple:
    start = time.time()
    p = subprocess.run([sys.executable, "-W", "error::SyntaxWarning", "-m", "unittest", job], cwd=HERE, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=240)
    ran = re.search(r"Ran (\d+) test", p.stderr)
    return job, p.returncode, int(ran.group(1)) if ran else 0, time.time() - start, p.stdout + p.stderr


begin, bad, total = time.time(), 0, 0
with ThreadPoolExecutor(max_workers=min(6, max(2, (os.cpu_count() or 2) // 2))) as pool:
    for job, code, count, secs, out in pool.map(run, jobs):
        total += count
        broken = code or not count
        bad += bool(broken)
        print(f"{'FAIL' if broken else 'ok  '} {job:<34} {count:>3} tests {secs:6.1f} s", flush=True)
        if broken:
            print(out[-5000:])
print(f"\n{total} tests, {bad} failed groups, {time.time() - begin:.0f} s")
sys.exit(bool(bad))
