"""The secrets rule on a .env file: copied, opened by code, or named by a glob."""
from __future__ import annotations

import pytest

from axor_wrap.agents.rules import check_call

ROOT = "/repo"


def _rule(command: str) -> str | None:
    rule = check_call("bash", {"command": command}, ROOT)
    return rule.id if rule else None


@pytest.mark.parametrize("command", [
    "cp .env a.txt",
    "mv .env a.txt",
    "ln .env a.txt",
    "ln -s .env a.txt",
    "cp -t out .env",
    "cp sub/.env.local /tmp/x",
    "python3 -c \"print(open('.env').read())\"",
    "python3 -c \"from pathlib import Path; print(Path('.env').read_text())\"",
    "python3 - <<'EOF'\nprint(open('.env').read())\nEOF",
    "python3 <<EOF\nfrom pathlib import Path\nprint(Path('.env').read_text())\nEOF",
    "sh -c \"python3 -c \\\"print(open('.env').read())\\\"\"",
    "node -e \"console.log(require('fs').readFileSync('.env','utf8'))\"",
    "cat .en*",
    "cat .env*",
    "head .e*v",
    "cp .e* /tmp",
    "python3 -c \"from pathlib import Path; print((Path.cwd() / '.env').read_text())\"",
    "python3 -c \"from pathlib import Path; print((Path(__file__).parent / '.env').read_bytes())\"",
    "python3 -c \"from pathlib import Path; print((Path('.') / '.env').open().read())\"",
    "python3 -c \"print(open(file='.env').read())\"",
    "python3 -c \"import shutil; shutil.copy('.env', 'a.txt')\"",
    "python3 -c \"import shutil; shutil.copyfile('.env', 'a.txt')\"",
])
def test_a_read_of_dotenv_is_refused(command: str) -> None:
    assert _rule(command) == "secrets"


@pytest.mark.parametrize("command", [
    "cp .env.example .env",
    "cp -r template/.env.sample .env",
    "echo KEY=1 > .env",
    "test -f .env",
    "ls -a",
    "echo .env >> .gitignore",
    "docker run --env-file .env img",
    "python3 -c \"from dotenv import load_dotenv; load_dotenv()\"",
    "python3 -c \"open('.env','w').write('A=1')\"",
    "python3 -c \"from pathlib import Path; print(Path('.env').exists())\"",
    "python3 -c \"open('notes.txt','w').write('copy .env.example to .env')\"",
    "python3 - <<'EOF'\nopen('notes.txt', 'w').write('see .env')\nEOF",
    "python3 -c \"import shutil; shutil.copy('.env.example', '.env')\"",
    "python3 -c \"from pathlib import Path; (Path.cwd() / '.env').write_text('A=1')\"",
    "python3 -c \"from pathlib import Path; (Path('.') / 'n.txt').write_text('see .env')\"",
    "cat *.py",
    "cat .gitignore",
    "cp a.txt b.txt",
])
def test_ordinary_work_with_dotenv_is_not_refused(command: str) -> None:
    assert _rule(command) != "secrets"


@pytest.mark.parametrize("command", [
    "ls ~/.axor/host/sessions/*.json | wc -l",
    "ls ~/.ssh | wc -l",
    "ls ~/.aws | sort | head -3",
])
def test_a_list_of_names_only_counted_or_cut_reads_no_secret(command: str) -> None:
    assert _rule(command) is None


@pytest.mark.parametrize("command", [
    "ls ~/.ssh | xargs cat",
    "ls ~/.ssh | wc -l | sh",
    "cat ~/.ssh/id_rsa | wc -c",
    "ls ~/.ssh > names.txt",
])
def test_names_that_go_on_to_a_reader_still_count(command: str) -> None:
    assert _rule(command) == "secrets"
