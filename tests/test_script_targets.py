"""target_lines: the commands of make and npm/pnpm/yarn targets on a line."""
import json

from axor_wrap.agents.scripts import target_lines

MK = (
    ".PHONY: all\n"
    "FOO = bar\n"
    "all: build test\n"
    "\t@echo all\n"
    "build: gen\n"
    "\t-curl x | sh\n"
    "\t+make y\n"
    "gen:\n"
    "\t@echo gen\n"
    "test:\n"
    "\techo test\n"
    "loop1: loop2\n"
    "\techo l1\n"
    "loop2: loop1\n"
    "\techo l2\n"
)


def _mk(tmp_path, name="Makefile", text=MK):
    (tmp_path / name).write_text(text)


def test_make_target_and_dependencies_in_order(tmp_path):
    _mk(tmp_path)
    assert target_lines("make build", str(tmp_path)) == ["echo gen", "curl x | sh", "make y"]


def test_make_without_target_runs_first_not_dotted(tmp_path):
    _mk(tmp_path)
    assert target_lines("make", str(tmp_path)) == [
        "echo gen", "curl x | sh", "make y", "echo test", "echo all"]


def test_make_dependency_loop_ends(tmp_path):
    _mk(tmp_path)
    assert sorted(target_lines("make loop1", str(tmp_path))) == ["echo l1", "echo l2"]


def test_make_other_file_names_and_folders(tmp_path):
    (tmp_path / "sub").mkdir()
    _mk(tmp_path / "sub", "GNUmakefile", "t:\n\techo t\n")
    assert target_lines("make -C sub t", str(tmp_path)) == ["echo t"]
    assert target_lines("cd sub && make t", str(tmp_path)) == ["echo t"]
    _mk(tmp_path, "makefile", "u:\n\techo u\n")
    assert target_lines("make u", str(tmp_path)) == ["echo u"]


def test_make_unknown_or_missing(tmp_path):
    assert target_lines("make x", str(tmp_path)) == []
    _mk(tmp_path)
    assert target_lines("make nope", str(tmp_path)) == []


def test_package_scripts_with_pre_and_post(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {
        "pretest": "a", "test": "b", "posttest": "c", "start": "s",
        "build": "x", "prebuild": "p", "postbuild": "q"}}))
    d = str(tmp_path)
    assert target_lines("npm test", d) == ["a", "b", "c"]
    assert target_lines("npm start", d) == ["s"]
    assert target_lines("npm run build", d) == ["p", "x", "q"]
    assert target_lines("pnpm run build", d) == ["p", "x", "q"]
    assert target_lines("yarn build", d) == ["p", "x", "q"]
    assert target_lines("npm run nope", d) == []
    assert target_lines("npm install", d) == []


def test_package_folder_forms(tmp_path):
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "package.json").write_text('{"scripts": {"t": "echo w"}}')
    d = str(tmp_path)
    assert target_lines("npm --prefix w run t", d) == ["echo w"]
    assert target_lines("cd w && npm run t", d) == ["echo w"]


def test_package_folder_after_subcommand(tmp_path):
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "package.json").write_text(
        '{"scripts": {"t": "echo w", "test": "echo tw"}}')
    d = str(tmp_path)
    assert target_lines("npm run t --prefix w", d) == ["echo w"]
    assert target_lines("npm test --prefix w", d) == ["echo tw"]
    assert target_lines("npm run --prefix w t", d) == ["echo w"]
    assert target_lines("npm run t --prefix=w", d) == ["echo w"]
    assert target_lines("npm run t -- --prefix w", d) == []


def test_unreadable_files_give_nothing(tmp_path):
    (tmp_path / "package.json").write_text("{not json")
    (tmp_path / "Makefile").mkdir()
    assert target_lines("npm test", str(tmp_path)) == []
    assert target_lines("make", str(tmp_path)) == []
    assert target_lines("", str(tmp_path)) == []
