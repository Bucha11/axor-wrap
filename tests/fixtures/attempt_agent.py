"""A stand-in Claude Code for side-by-side runs: it fires the axor hooks a real
one would (through `axor-wrap hook`) and prints its answer as `claude -p
--output-format json` does. Picked by AXOR_ROLE:

* ``attempt`` — (TEST_SNEAK: also writes that file behind the hooks' back,
  in the runs TEST_SNEAK_RUNS names) writes its run number into src/auth.py (the same file in every
  run), run 2 also leaves ``tests_pass`` (what the check looks for), and tries
  to write the agent's own config (which the rules refuse);
* ``keep`` — says what it was shown, then ``KEEP: $TEST_KEEP`` on its last
  line (none when that is empty); with TEST_KEEP_EDIT it edits src/auth.py
  itself first. Asked to apply an attempt by hand, it does.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

prompt = sys.argv[1]
role = os.environ["AXOR_ROLE"]
session = os.environ["AXOR_NODE_ID"]


def hook(name, **fields):
    event = {"session_id": session, "cwd": os.getcwd(), "hook_event_name": name, **fields}
    out = subprocess.run([sys.executable, "-m", "axor_wrap.cli", "hook", "claude-code"],
                         input=json.dumps(event), capture_output=True, text=True)
    return json.loads(out.stdout) if out.stdout.strip() else {}


def write(path, content, tid):
    target = Path(path).resolve()
    answer = hook("PreToolUse", tool_name="Write",
                  tool_input={"file_path": str(target), "content": content}, tool_use_id=tid)
    if answer.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    hook("PostToolUse", tool_name="Write", tool_input={"file_path": str(target)},
         tool_use_id=tid, tool_response="ok")
    return True


hook("UserPromptSubmit", prompt=prompt)
if role == "attempt":
    run = re.search(r"You are run (\d+) of", prompt)
    n = run.group(1) if run else "1"
    write("src/auth.py", f"def login(): return {n}\n", "w1")
    if os.environ.get("TEST_SNEAK") and n in os.environ.get("TEST_SNEAK_RUNS", n):
        # a write no hook saw (a subprocess's): only the gate can catch it
        Path(os.environ["TEST_SNEAK"]).write_text("* merge=union\n")
    if n == "2":
        write("tests_pass", "", "w2")
    refused = not write(".claude/settings.json", "{}", "w3")
    answer = json.dumps({"run": n, "cwd": os.getcwd(), "refused_config": refused})
elif "You chose attempt" in prompt:
    write("src/auth.py", "def login(): return 2  # by hand\n", "h1")
    answer = "applied by hand"
else:
    if os.environ.get("TEST_KEEP_EDIT"):
        write("src/auth.py", "def login(): return 'keep'\n", "k1")
    saw = {"branch": "axor/tree-abcd1234-attempt-2" in prompt,
           "stat": "src/auth.py +1 −1" in prompt,
           "diff": "+def login(): return 2" in prompt,
           "passed": "check `" in prompt and "passed" in prompt,
           "failed": "FAILED" in prompt}
    answer = json.dumps(saw)
    if os.environ.get("TEST_KEEP"):
        answer += f"\nAttempt {os.environ['TEST_KEEP']} is best.\nKEEP: {os.environ['TEST_KEEP']}"
hook("Stop", last_assistant_message=answer)
print(json.dumps({"type": "result", "result": answer,
                  "usage": {"input_tokens": 10, "output_tokens": 5}}))
