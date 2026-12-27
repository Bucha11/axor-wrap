"""Folders for what package managers keep in the home folder. The sandbox of an
agent on a swarm host cannot write there, and most of them fail without it. One
run's own, removed when it ends: what another agent left is not trusted."""
from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path

# each by the name its tool reads
_FOLDERS = {
    "npm_config_cache": "npm",
    "PNPM_HOME": "pnpm",
    "YARN_GLOBAL_FOLDER": "yarn",        # yarn 2 and newer; yarn 1 finds a place itself
    "COREPACK_HOME": "corepack",
    "BUN_INSTALL_CACHE_DIR": "bun",
    "PIP_CACHE_DIR": "pip",
    "UV_CACHE_DIR": "uv",
    "POETRY_CACHE_DIR": "poetry",
    "GOPATH": "go",                      # what it checked modules against
    "GOMODCACHE": "go-mod",
    "GOCACHE": "go-build",
    "CARGO_HOME": "cargo",
    "GRADLE_USER_HOME": "gradle",
    "COMPOSER_CACHE_DIR": "composer",
    "BUNDLE_USER_HOME": "bundle",
    "GEM_HOME": "gems",                  # Bundler installs there too
    "GEM_SPEC_CACHE": "gem-specs",
}
# the person's own settings that stand in a folder replaced above: still read
_KEPT = {"CARGO_HOME": (".cargo", ("config.toml", "config", "credentials.toml", "credentials")),
         "GRADLE_USER_HOME": (".gradle", ("gradle.properties", "init.gradle", "init.gradle.kts", "init.d")),
         "BUNDLE_USER_HOME": (".bundle", ("config",))}


# a bash and a zsh started for the agent read these first (see the files). They are
# the package's: where an agent may write, a shell outside its sandbox reads nothing
_SHELL = Path(__file__).parent / "sandbox_shell"


def make(env: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    """``(the folder, env with every tool's cache in it)``."""
    top = Path(tempfile.mkdtemp(prefix="axor-caches-"))
    taken = {k.lower() for k in _FOLDERS if k.islower()}        # npm reads either case
    out = {k: v for k, v in env.items() if k.lower() not in taken}
    for name, folder in _FOLDERS.items():
        (top / folder).mkdir()
        out[name] = str(top / folder)
    for name, (usual, files) in _KEPT.items():
        own = Path(env.get(name) or Path(env.get("HOME") or Path.home()) / usual)
        for f in files:
            with contextlib.suppress(OSError):                  # no links here: without them
                if (own / f).exists():
                    (Path(out[name]) / f).symlink_to((own / f).resolve())
    if env.get("GEM_HOME") and not env.get("GEM_PATH"):         # a last separator: and the usual ones
        out["GEM_PATH"] = env["GEM_HOME"] + os.pathsep
    # pnpm refuses a node_modules made from another store, and the next run on this
    # tree has another folder: so its store stands in there (pnpm 11 reads the second)
    out["npm_config_store_dir"] = out["pnpm_config_store_dir"] = "node_modules/.pnpm-store"
    # corepack takes yarn from a site of its own unless a registry is named
    out.setdefault("COREPACK_NPM_REGISTRY", "https://registry.npmjs.org")
    # Maven has no variable for its repository alone
    out["MAVEN_OPTS"] = f"{env.get('MAVEN_OPTS', '')} -Dmaven.repo.local={top / 'maven'}".strip()
    out |= {"AXOR_CACHES": str(top), "BASH_ENV": str(_SHELL / "bash"), "ZDOTDIR": str(_SHELL),
            "AXOR_BASH_ENV": env.get("BASH_ENV", ""), "AXOR_ZDOTDIR": env.get("ZDOTDIR", "")}
    # a bash started over a socket (Node's are) with none set takes it for a remote
    # login, and skips BASH_ENV
    out.setdefault("SHLVL", "1")
    return str(top), out


def remove(top: str) -> None:
    for folder, inner, _ in os.walk(top):                       # Go leaves its modules read-only
        for d in inner:
            path = os.path.join(folder, d)
            if not os.path.islink(path):
                with contextlib.suppress(OSError):
                    os.chmod(path, stat.S_IRWXU)
    shutil.rmtree(top, ignore_errors=True)
