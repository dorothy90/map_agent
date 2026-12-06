"""Two employees' concurrent sandbox results land in separate folders keyed like their session cwd."""
import asyncio
from pathlib import Path
import shlex
import sys

from harness.isolation.backend import isolation_backend
from harness.original_gateway_worker import employee_work_directory
from harness.tests.test_isolation_backend import isolation, scoped_request


def test_concurrent_employee_results_never_share_a_folder(monkeypatch, tmp_path):
    config = isolation(tmp_path)
    spawn = asyncio.create_subprocess_exec

    async def local_spawn(*command, **kwargs):
        remote = shlex.split(scoped_request(command[-1])['command'])
        return await spawn(sys.executable, *remote[1:], **kwargs)

    monkeypatch.setattr('harness.isolation.backend.asyncio.create_subprocess_exec', local_spawn)
    employees = ('E10001', 'E20002')
    backends = {user: isolation_backend(config, f'run-{index}', user) for index, user in enumerate(employees)}

    async def turns():
        return await asyncio.gather(*(backends[user].upload_bytes(f'owner\n{user}\n'.encode() * 2000)
                                      for user in employees for _ in range(3)))

    paths = dict(zip([user for user in employees for _ in range(3)], map(Path, asyncio.run(turns()))))
    written = {user: [Path(p) for p in backends[user].results_dir.iterdir()] for user in employees}
    for user in employees:
        assert len(written[user]) == 3
        assert all(path.read_text().splitlines()[1] == user for path in written[user])
        assert paths[user].parent == backends[user].results_dir
        # Same 사번 string, same hash: the results folder pairs with the session work folder.
        shared = tmp_path / 'profiles' / 'original-shared'
        assert backends[user].results_dir.parent.name == employee_work_directory(shared, user).name
    assert backends['E10001'].results_dir != backends['E20002'].results_dir
