import asyncio
import sys
from types import SimpleNamespace

import pytest

from harness.config import Settings, WindowsIsolationSettings
from harness.isolation import windows_launcher
from harness.evals import preflight


@pytest.fixture
def preflight_services(monkeypatch):
    monkeypatch.setattr(preflight, 'load_dotenv', lambda: None)

    async def ping(*args):
        return {'ok': 1}

    client = SimpleNamespace(admin=SimpleNamespace(command=ping), close=lambda: None)
    monkeypatch.setattr(preflight, 'HarnessStore', lambda *args: SimpleNamespace(client=client))

    class Model:
        def bind_tools(self, *args, **kwargs):
            return self

        async def ainvoke(self, *args):
            return SimpleNamespace(tool_calls=[{'name': 'check_connection'}])

    monkeypatch.setattr(preflight, 'build_model', lambda *args: Model())

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def cursor(self):
            return self

        def execute(self, *args):
            pass

        def fetchone(self):
            return (1,)

    monkeypatch.setitem(sys.modules, 'oracledb', SimpleNamespace(connect=lambda **kwargs: Connection()))
    search = SimpleNamespace(indices=SimpleNamespace(exists=lambda **kwargs: True))
    monkeypatch.setitem(sys.modules, 'fail_history_tools', SimpleNamespace(
        _get_opensearch_client=lambda: search, _OPENSEARCH_INDEX='fixture'))


def test_preflight_uses_configured_isolation(monkeypatch, isolated_settings_env, preflight_services):
    settings = Settings.from_env()
    monkeypatch.setattr(preflight.Settings, 'from_env', lambda: settings)
    calls = []

    class Runtime:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        async def execute(self, *args):
            return {'status': 'success'}

    monkeypatch.setattr(preflight, 'ProcessRuntime', Runtime)
    results = asyncio.run(preflight.check())

    assert results['python']['ok'] is True
    assert results['python']['runtime'] == 'isolated'
    assert calls[0]['isolation'] is settings.isolation
    assert calls[0]['principal_id'] == settings.principal
    assert calls[0]['session_id'] == 'preflight'
    assert calls[0]['run_id'].startswith('preflight-')


@pytest.mark.parametrize('launch_fails', [False, True])
def test_preflight_windows_python(monkeypatch, tmp_path, preflight_services, launch_fails):
    isolation = WindowsIsolationSettings.model_construct(
        home=tmp_path, work_root=tmp_path / 'work', analysis_venv=tmp_path / 'analysis')
    settings = Settings.model_construct(isolation=isolation)
    monkeypatch.setattr(preflight.Settings, 'from_env', lambda: settings)
    monkeypatch.setattr(windows_launcher, 'ensure_private_root', lambda p: p.mkdir(exist_ok=True))

    def launch(*, cwd, argv, **kwargs):
        if launch_fails:
            raise OSError('Python launcher unavailable')
        flags = ['-I', '-B', '-X', 'utf8', '-u']
        return [sys.executable, *flags, '-c',
                'import os,runpy,sys; os.chdir(sys.argv[1]); sys.argv=sys.argv[2:]; '
                "runpy.run_path(sys.argv[0],run_name='__main__')", str(cwd), *argv[len(flags):]]

    monkeypatch.setattr(windows_launcher, 'command', launch)
    results = asyncio.run(preflight.check())

    if launch_fails:
        assert results['python'] == {'ok': False, 'runtime': 'isolated', 'error_type': 'OSError'}
    else:
        assert results['python'] == {'ok': True, 'runtime': 'isolated', 'error': None}
