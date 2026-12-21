import asyncio
import os
import shutil

from axor_wrap.agents import sidecar as sc


class _Server:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


def _fake(monkeypatch):
    async def listen(on_client, path):
        open(path, "w").close()
        return _Server()

    monkeypatch.setattr(sc, "_listen", listen)


def test_sidecar_ends_when_workspace_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "CHECK_EVERY", 0.2)
    _fake(monkeypatch)
    root = tmp_path / "ws"
    root.mkdir()
    path = str(tmp_path / "s.sock")

    async def run():
        task = asyncio.create_task(sc.serve(str(root), path, idle=60))
        await asyncio.sleep(0.5)
        shutil.rmtree(root)
        await asyncio.wait_for(task, 5)

    asyncio.run(run())
    assert not os.path.exists(path)


def test_sidecar_lives_while_workspace_exists(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "CHECK_EVERY", 0.1)
    _fake(monkeypatch)
    root = tmp_path / "ws"
    root.mkdir()
    path = str(tmp_path / "s.sock")

    async def run():
        task = asyncio.create_task(sc.serve(str(root), path, idle=60))
        await asyncio.sleep(0.6)
        alive = not task.done()
        task.cancel()
        return alive

    assert asyncio.run(run())
