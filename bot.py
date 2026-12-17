"""Bug bot: run checks, ask Gemini for a fix, keep it only if checks pass."""
import ast
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MODELS = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
PATCH = Path(os.environ.get("PATCH_FILE", "fix.patch"))


def run(*cmd):
    # Tests run repo (and AI-written) code, so they never get the API key.
    env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=600)


def checks():
    lint = run("ruff", "check", ".", "--output-format=concise", "--exclude", "bot.py")
    test = run(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    if test.returncode == 5:
        sys.exit("No tests found. Add tests first, or fixes cannot be verified.")
    ok = lint.returncode == 0 and test.returncode == 0
    return ok, lint.stdout + lint.stderr + test.stdout + test.stderr


def is_test(path):
    p = Path(path)
    return "tests" in p.parts or p.name.startswith("test_") or p.name in ("conftest.py", "bot.py")


def pick_files(report):
    tracked = run("git", "ls-files", "*.py").stdout.split()
    hit = [f for f in tracked if f in report]
    for f in [f for f in hit if is_test(f)]:
        for node in ast.walk(ast.parse(Path(f).read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            for name in names:
                path = name.replace(".", "/") + ".py"
                hit += [t for t in tracked if t == path or t.endswith("/" + path)]
    hit = list(dict.fromkeys(hit))
    return [f for f in hit if not is_test(f)][:4], [f for f in hit if is_test(f)][:3]


def ask(model, body):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": os.environ["GEMINI_API_KEY"]},
    )
    with urllib.request.urlopen(req, timeout=300) as res:
        parts = json.load(res)["candidates"][0]["content"]["parts"]
    return json.loads("".join(p.get("text", "") for p in parts))


def call_gemini(prompt):
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json"},
    }
    for model in MODELS:
        for wait in (20, 60, 0):
            try:
                return ask(model, body)
            except urllib.error.HTTPError as e:
                print(f"{model}: HTTP {e.code}")
                if e.code == 404:
                    break
                if e.code not in (429, 500, 503, 504):
                    raise
                time.sleep(wait)
    sys.exit("Gemini is unavailable right now. Run the workflow again later.")


def main():
    ok, report = checks()
    if ok:
        print("All checks pass. Nothing to fix.")
        return
    editable, context = pick_files(report)
    if not editable:
        sys.exit("Could not locate the source file:\n" + report[-3000:])

    def show(files):
        return "\n".join(f"=== {f} ===\n{Path(f).read_text(encoding='utf-8')}" for f in files)

    prompt = (
        "Fix the bug behind these check failures with the smallest possible change. "
        "Do not disable lint rules or special-case the tests. "
        'Reply as JSON: {"files": [{"path": "...", "content": "full new file"}]}. '
        'If you are unsure, reply {"files": []}.\n\n'
        f"FAILURES:\n{report[-8000:]}\n\nEDITABLE FILES:\n{show(editable)}\n\n"
        f"TESTS (read only):\n{show(context)}"
    )
    changes = [c for c in call_gemini(prompt)["files"] if c["path"] in editable]
    if not changes:
        print("No safe fix suggested.")
        return
    originals = {c["path"]: Path(c["path"]).read_bytes() for c in changes}
    for c in changes:
        Path(c["path"]).write_text(c["content"], encoding="utf-8", newline="\n")

    ok, report = checks()
    if ok:
        diff = subprocess.run(["git", "diff", "--binary", "--", *originals], capture_output=True).stdout
        PATCH.write_bytes(diff)
        print("Verified fix saved.")
    else:
        for path, data in originals.items():
            Path(path).write_bytes(data)
        print("Fix did not pass the checks, discarded.\n" + report[-3000:])


if __name__ == "__main__":
    main()
