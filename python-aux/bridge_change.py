#!/usr/bin/env python3
"""One-command bridge change gate (cleanup batch D, 2026-12-12).

  bridge_change.py --what "..." --why "..." --rollback "..." \
      --files a.py,b.py [--approved-by Bruce] [--commit-msg "..."] \
      [--dry-run]

Runs the FULL offline test suites (tests/test_*.py) + py_compile +
bash -n; only if everything passes does it write the audit-trail
entry and make a local git commit of exactly the listed files.
Any failure stops before audit/commit (exit 1) -- the change
three-piece set (tests -> audit -> commit) is no longer by memory.
Never pushes (GitHub push is the responder's approval-gated step).
--dry-run runs tests only.
"""
import argparse
import glob
import os
import subprocess
import sys

BASE = os.path.expanduser("~/workspace/wechat-bridge")
sys.path.insert(0, BASE)


def run_tests(base=None):
    base = base or BASE
    results = []
    for path in sorted(glob.glob(os.path.join(base, "tests",
                                              "test_*.py"))):
        r = subprocess.run([sys.executable, path], cwd=base,
                           capture_output=True, text=True,
                           timeout=300)
        results.append((os.path.basename(path), r.returncode == 0))
        if r.returncode != 0:
            print("FAIL", path)
            print((r.stdout + r.stderr)[-2000:])
    r = subprocess.run([sys.executable, "-m", "py_compile"] +
                       sorted(glob.glob(os.path.join(base, "*.py"))),
                       cwd=base, capture_output=True, text=True)
    results.append(("py_compile", r.returncode == 0))
    for path in sorted(glob.glob(os.path.join(base, "*.sh")) +
                       glob.glob(os.path.join(base, "tools", "*.sh"))):
        r = subprocess.run(["bash", "-n", path],
                           capture_output=True, text=True)
        results.append(("bash -n " + os.path.basename(path),
                        r.returncode == 0))
    return results


def main(argv=None):
    p = argparse.ArgumentParser(prog="bridge_change.py")
    p.add_argument("--what", required=True)
    p.add_argument("--why", required=True)
    p.add_argument("--rollback", required=True)
    p.add_argument("--files", required=True,
                   help="comma-separated files to commit")
    p.add_argument("--approved-by", default=None)
    p.add_argument("--commit-msg", default=None)
    p.add_argument("--who", default="Luna")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    files = [f.strip() for f in a.files.split(",") if f.strip()]
    results = run_tests()
    passed = sum(1 for _, ok in results if ok)
    for name, ok in results:
        print(("PASS " if ok else "FAIL ") + name)
    if passed != len(results):
        print("STOP: %d/%d checks passed; no audit, no commit"
              % (passed, len(results)))
        return 1
    test_summary = "%d/%d checks PASS (full suites+py_compile+bash -n)" \
        % (passed, len(results))
    if a.dry_run:
        print("dry-run:", test_summary)
        return 0
    import audit_trail
    audit_trail.record(who=a.who, what=a.what, why=a.why,
                       test=test_summary, rollback=a.rollback,
                       files=files, approved_by=a.approved_by)
    subprocess.run(["git", "add", "--"] + files, cwd=BASE, check=True)
    msg = a.commit_msg or a.what
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=BASE,
                   check=True)
    out = subprocess.run(["git", "log", "--oneline", "-1"], cwd=BASE,
                         capture_output=True, text=True)
    print("committed:", out.stdout.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
