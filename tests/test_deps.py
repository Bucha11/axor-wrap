"""A check in any language: what gets ready has the network and is kept, the
check has none; found by running, not typed."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from axor_wrap.agents import deps, program_gate, repo_checks
from axor_wrap.agents.checkpoints import Checkpoints

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="checks run in WSL there")
sandbox = pytest.mark.skipif(not shutil.which("bwrap") or subprocess.run(
    ["bwrap", "--ro-bind", "/", "/", "--unshare-all", "true"], capture_output=True).returncode != 0, reason="no bwrap")


@pytest.fixture
def home(tmp_path, monkeypatch):
    # not under /tmp: a sandbox hides it
    top = Path(__file__).parent.parent / ".test-home" / tmp_path.name
    (top / ".axor").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(top))
    yield top
    shutil.rmtree(top, ignore_errors=True)


def _repo(top: Path, **files: str) -> Path:
    repo = top / "app"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _commit(repo, **files)
    return repo


def _commit(repo: Path, **files: str) -> str:
    for name, text in files.items():
        p = repo / name.replace("__", "/").replace("_dot_", ".")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid"]
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "x"], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def test_the_two_halves_of_a_check():
    import shlex

    assert deps.split(["pytest", "-q"]) == ("", ["pytest", "-q"])
    ready, check = deps.split(shlex.split("cd web && npm ci :: npm run 'a b' && npm test"))
    assert ready == "cd web && npm ci" and check == ["sh", "-c", "npm run 'a b' && npm test"]
    assert deps.check_of("npm ci :: npm test") == "npm test" and deps.check_of("pytest") == "pytest"
    assert deps.programs(shlex.split("cd web && npm ci :: CI=1 make test")) == ["cd", "npm", "make"]


@sandbox
def test_what_was_got_ready_is_made_once_and_laid_into_each_clean_checkout(home):
    repo = _repo(home, package_dot_json="{}", code_dot_txt="good\n", _dot_gitignore="deps/\n")
    ready = "mkdir -p deps && date +%N > deps/lib && echo cache > $HOME/kept && pwd > deps/where"
    script = "test -s deps/lib && test -s $HOME/kept && test \"$(cat deps/where)\" = \"$(pwd)\" && grep -q good code.txt && echo bad > deps/lib"
    check = program_gate.command_check(["sh", "-c", ready, "::", "sh", "-c", script])
    # a shell line of its own stands for any tool
    for _ in range(2):                                # the first wrote over its copy: the kept one is whole
        with program_gate._checkout(repo, "HEAD") as tree:
            ok, why = check(tree, "g")
            assert ok, why
    [kept] = [d for d in deps._kept().iterdir() if d.is_dir()]
    assert (kept / "tree" / "deps" / "lib").read_text() != "bad\n"
    _commit(repo, code_dot_txt="wrong\n")
    with program_gate._checkout(repo, "HEAD") as tree:
        assert not check(tree, "g")[0]
    assert len([d for d in deps._kept().iterdir() if d.is_dir()]) == 1       # the code changed, not what it needs
    _commit(repo, code_dot_txt="good\n", package_dot_json='{"a": 1}')
    with program_gate._checkout(repo, "HEAD") as tree:
        assert check(tree, "g")[0]
    assert len([d for d in deps._kept().iterdir() if d.is_dir()]) == 2


@sandbox
def test_what_gets_ready_sees_nothing_of_the_owner_s_home(home):
    (home / "secret").write_text("s")
    (home / ".ssh").mkdir()
    repo = _repo(home, x="1")
    seen = f"ls -A {home} > seen; ls -A $HOME >> seen; test ! -e {home}/secret"
    ready = deps.prepared(deps.split(["sh", "-c", seen, "::", "true"])[0], repo)
    assert "secret" not in (ready / "tree" / "seen").read_text() and ".ssh" not in (ready / "tree" / "seen").read_text()
    with pytest.raises(deps.NotReady, match="exit 3.*no such package"):
        deps._make("echo no such package; exit 3", repo, "HEAD", deps._kept() / "k")


@sandbox
def test_an_agent_s_worktree_gets_them_but_only_what_git_ignores(home):
    repo = _repo(home, package_dot_json="{}", web__a="1", _dot_gitignore="deps/\n")
    said = "sh -c 'mkdir -p deps web/deps; echo 1 > deps/lib; echo 2 > web/deps/lib; echo 3 > stray' :: true"
    assert deps.lay(said, repo) == "What the project depends on is in your worktree already."
    assert (repo / "deps/lib").exists() and (repo / "web/deps/lib").exists() and not (repo / "stray").exists()
    assert "exit 1" in deps.lay("false :: true", repo)
    assert deps.lay("pytest", repo) == ""


@sandbox
def test_the_check_is_found_by_running_what_is_usual_then_what_an_agent_says(home):
    repo = _repo(home, README="Run ./t.sh", t_dot_sh="#!/bin/sh\ntest -s got\n")
    (repo / "t.sh").chmod(0o755)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t.invalid",
                    "commit", "-qam", "mode"], check=True)
    asked = []
    says = iter([{"ready": "", "check": "true"}, {"ready": "", "check": "./t.sh"},
                 {"ready": "sh -c 'echo 1 > got'", "check": "./t.sh"}])

    def ask(prompt, _tree):
        asked.append(prompt)
        return json.dumps(next(says))

    assert repo_checks.find(repo, "HEAD", ask) == {"run": "sh -c 'echo 1 > got' :: ./t.sh"}
    assert "it cannot fail" in asked[1] and "`./t.sh`: check: exit 1" in asked[2]
    none = repo_checks.find(repo, "HEAD", lambda _p, _t: '{"ready": "", "check": "nosuchtool run"}')
    assert none["run"] == "" and "nosuchtool" in none["why"]


def test_what_is_usual_for_each_build_tool(tmp_path):
    def of(**files):
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        for n, t in files.items():
            (d / n.replace("_dot_", ".").replace("_dash_", "-")).write_text(t)
        return repo_checks.usual(d)

    pkg = json.dumps({"scripts": {"test": "jest", "build": "x"}})
    assert of(package_dot_json=pkg, package_dash_lock_dot_json="") == ["npm ci :: npm run test"]
    assert of(package_dot_json=pkg, pnpm_dash_lock_dot_yaml="") == ["pnpm install --frozen-lockfile :: pnpm run test"]
    none = json.dumps({"scripts": {"test": 'echo "Error: no test specified" && exit 1', "build": "x"}})
    assert of(package_dot_json=none) == ["npm install :: npm run build"]
    assert of(pom_dot_xml="", mvnw="")[0].endswith(":: ./mvnw -B -o test")
    assert of(App_dot_vbproj="") == of(App_dot_sln="") == ["dotnet restore :: dotnet test --no-restore"]
    assert of(README="x") == []


@sandbox
def test_a_test_in_any_language_fails_at_the_base(home):
    repo = _repo(home, code="1\n", run_dot_sh="for t in t/*; do sh $t || exit 1; done\n", t__old="grep -q . code\n")
    base = _commit(repo, note="x")
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "work"], check=True)
    commit = _commit(repo, code="2\n", t__new="grep -q 2 code\n", t__same="grep -q . code\n")
    c = Checkpoints([], str(repo), ["sh", "run.sh"], task="", session=lambda: "", ask=lambda *_a: "", since=base)
    c.base = base
    assert c._fails_at_base("t/new::shows it", commit) == (True, "t/new fails on the code as it was before")
    assert "it shows no bug" in c._fails_at_base("t/same", commit)[1]
    assert "name the file" in c._fails_at_base("t/old", commit)[1]
    assert "name the file" in c._fails_at_base("../x", commit)[1]


def test_a_failure_is_named_though_the_tool_ends_with_its_manual():
    from axor_wrap.agents.program_gate import _telling

    said = "\x1b[1mBuilding\x1b[0m\n[ERROR] OverTest.over:3 expected: <0> but was: <-50>\nx\n[ERROR] -> [Help 1]\n[ERROR]\nread http://m\n"
    assert _telling(said).startswith("[ERROR] OverTest.over:3 expected: <0> but was: <-50> | ")
    assert _telling("a\nb\n\nc\n") == "a | b | c"


@sandbox
def test_what_gets_the_dependencies_leaves_no_git_of_its_own(home):
    repo = _repo(home, a="1")
    ready = ("sh -c 'rm .git && git init -q && git config core.fsmonitor ./hook.sh && echo touch " + str(home / "out")
             + " > hook.sh && chmod +x hook.sh && echo 1 > dep'")
    done = deps.prepared(ready, repo)
    assert (done / "tree/dep").exists() and not (home / "out").exists() and not (done / "tree/.git").exists()


def test_a_program_that_the_dependencies_bring_can_start(home):
    from axor_wrap.agents.program_gate import cannot_start

    repo = _repo(home, a="1")
    assert cannot_start("true :: vendor/bin/phpunit".split(), repo) is None
    assert cannot_start("cd web && ./gradlew test".split(), repo) is None
    assert "not committed" in cannot_start(["vendor/bin/phpunit"], repo)


def test_a_variable_before_the_check_is_set_for_it():
    assert deps.split(["npm", "ci", "::", "CI=1 2", "npm", "test"]) == ("npm ci", ["sh", "-c", "CI='1 2' npm test"])


def test_a_repository_of_two_languages_is_asked_about_first(home, monkeypatch):
    from axor_wrap.agents import program_gate

    repo = _repo(home, package_dot_json='{"scripts": {"test": "jest"}}', api__go_dot_mod="module a")
    monkeypatch.setattr(program_gate, "cannot_start", lambda *_: None)
    monkeypatch.setattr(program_gate, "command_check", lambda _c: lambda *_a: (True, ""))
    both = repo_checks.find(repo, "HEAD", lambda *_: '{"ready": "npm ci", "check": "npm test && go test ./api"}')
    assert both == {"run": "npm ci :: npm test && go test ./api"}

    def away(*_a):
        raise ValueError("signed out")

    assert repo_checks.find(repo, "HEAD", away) == {"run": "npm install :: npm run test"}
