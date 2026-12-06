"""Bootstrap and connect to one standalone original Hermes employee gateway."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
import faulthandler
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time

import yaml


ENGINE_ROOT = Path(__file__).resolve().parent / 'engine'
WORK_DIRECTORY = 'original-work'
YIELD_PLUGIN = 'yield-harness-tools'


class OriginalGatewayError(RuntimeError):
    pass


def _load_engine_path():
    # The old chat worker imports this same checkout in its own subprocess.
    engine = str(ENGINE_ROOT)
    if engine not in sys.path:
        sys.path.insert(0, engine)


def provision_original_profile(profile: Path) -> Path:
    from .native_hermes import profile_write_lock

    yield_tools = os.environ.get('HARNESS_ORIGINAL_YIELD_TOOLS') == '1'
    sandboxed_python = False
    if yield_tools:
        from .original_plugin_runtime import business_settings
        try:
            sandboxed_python = business_settings().web_python_enabled
        except RuntimeError as exc:
            raise OriginalGatewayError(str(exc)) from None
    profile.mkdir(parents=True, mode=0o700, exist_ok=True)
    cwd = profile / WORK_DIRECTORY
    cwd.mkdir(mode=0o700, exist_ok=True)
    config = profile / 'config.yaml'
    with profile_write_lock(profile):
        content = yaml.safe_load(config.read_text(encoding='utf-8')) if config.exists() else {}
        if content is None:
            content = {}
        if not isinstance(content, dict):
            raise OriginalGatewayError('invalid_profile_config')
        managed = {
            **content,
            'model': content.get('model') or json.loads(os.environ.get('HARNESS_ORIGINAL_MODEL_CONFIG', '{}')),
            # standalone pins the one shared gateway to this profile. Without it the
            # engine default multiplexes every sibling (old-mode per-user) profile.
            'gateway': {**(content.get('gateway') or {}), 'standalone': True, 'managed_workers': False},
            'agent': {**(content.get('agent') or {}), 'environment_probe': False},
            'display': {**(content.get('display') or {}), 'busy_input_mode': 'queue'},
            'delegation': {**(content.get('delegation') or {}), 'orchestrator_enabled': False},
            'terminal': {**(content.get('terminal') or {}), 'cwd': str(cwd)},
            'platform_toolsets': {'cli': list(EMPLOYEE_TOOLSETS) if yield_tools else [], 'acp': []},
            'mcp_servers': {},
            'hooks': [],
            'plugins': {'enabled': [YIELD_PLUGIN] if yield_tools else [],
                        'entries': {YIELD_PLUGIN: {'granted_capabilities': ['tools.override']}} if sandboxed_python else {}},
        }
        if yield_tools:
            managed['tools'] = {**(content.get('tools') or {}), 'tool_search': {'enabled': 'off'}}
            plugin = profile / 'plugins' / YIELD_PLUGIN
            if any(path.is_symlink() for path in (profile / 'plugins', plugin,
                                                  plugin / 'plugin.yaml', plugin / '__init__.py')):
                raise OriginalGatewayError('invalid_employee_gateway_binding')
            plugin.mkdir(parents=True, exist_ok=True)
            (plugin / 'plugin.yaml').write_text(
                f'name: {YIELD_PLUGIN}\nversion: 1.0.0\ndescription: Company-owned Yield tools\n')
            (plugin / '__init__.py').write_text('from harness.original_yield_plugin import register\n')
        if managed != content:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=profile,
                                             delete=False) as pending:
                yaml.safe_dump(managed, pending, allow_unicode=True)
            try:
                os.replace(pending.name, config)
            finally:
                Path(pending.name).unlink(missing_ok=True)
    return cwd


def validate_employee_descriptor(profile: Path, descriptor, *, expected_pid: int) -> bool:
    if not isinstance(descriptor, dict):
        return False
    served = descriptor.get('served_profiles')
    if (descriptor.get('state') != 'ready' or descriptor.get('pid') != expected_pid
            or not isinstance(served, list) or len(served) != 1 or not isinstance(served[0], dict)):
        return False
    return all(isinstance(home, str) and Path(home).resolve() == profile.resolve()
               for home in (descriptor.get('hermes_home'), served[0].get('home'), served[0].get('profile_id')))


def discover_employee_gateway(profile: Path, *, expected_pid: int | None = None):
    """Return the validated native endpoint only for the worker we started."""
    _load_engine_path()
    from hermes_cli.gateway_runtime import discover_gateway_endpoint
    from hermes_cli.gateway_runtime_discovery import query_identify

    profile = profile.resolve()
    try:
        descriptor = query_identify(profile, timeout=1)
    except (OSError, ValueError):
        return None
    if expected_pid is None:
        expected_pid = descriptor.get('pid')
    if type(expected_pid) is not int or expected_pid <= 0:
        return None
    if not validate_employee_descriptor(profile, descriptor, expected_pid=expected_pid):
        return None
    discovery = discover_gateway_endpoint(profile, timeout=1)
    endpoint = discovery.endpoint
    if (discovery.state != 'ready' or endpoint is None or endpoint.control_home is not None
            or endpoint.instance_id != descriptor.get('instance_id')
            or endpoint.api_origin != descriptor.get('api_origin')
            or Path(endpoint.profile_id).resolve() != profile):
        return None
    return endpoint


# The old web worker's chat toolsets (yield + clarify), as native toolset names.
EMPLOYEE_TOOLSETS = ('yield', 'clarify')


def employee_session_create_params(cwd: Path) -> dict:
    return {'source': 'cli', 'cwd': str(cwd.resolve()),
            'toolsets': list(EMPLOYEE_TOOLSETS) if os.environ.get('HARNESS_ORIGINAL_YIELD_TOOLS') == '1' else []}


def employee_work_directory(profile: Path, principal_id: str) -> Path:
    """One employee's session cwd inside the shared profile, keyed like their sandbox results."""
    from .isolation.backend import principal_hash

    return profile / WORK_DIRECTORY / principal_hash(principal_id)


def require_employee_session_policy(info: dict, *, cwd: Path):
    if info.get('launch_request') != employee_session_create_params(cwd):
        raise OriginalGatewayError('incompatible_creation_policy')


def _request_employee_ticket(profile: Path, endpoint, subject: str) -> str:
    timeout = 5
    size_limit = 64 * 1024
    request = json.dumps({'protocol': 1, 'id': 1, 'verb': 'session-ticket', 'params': {
        'profile_id': endpoint.profile_id, 'instance_id': endpoint.instance_id,
        'purpose': 'interactive', 'scope': 'profile', 'subject': subject,
    }}).encode() + b'\n'
    try:
        if os.name == 'nt':
            from gateway.runtime_bootstrap_windows import query_runtime_control

            response = query_runtime_control(profile, request, timeout)
        else:
            from hermes_cli.gateway_runtime_discovery import connect_private

            deadline = time.monotonic() + timeout
            response = bytearray()
            with connect_private(profile, timeout) as peer:
                peer.settimeout(deadline - time.monotonic())
                peer.sendall(request)
                while b'\n' not in response and len(response) < size_limit:
                    peer.settimeout(deadline - time.monotonic())
                    chunk = peer.recv(min(4096, size_limit - len(response)))
                    if not chunk:
                        break
                    response.extend(chunk)
        if len(response) > size_limit or not response.endswith(b'\n'):
            raise ValueError
        envelope = json.loads(response)
    except (OSError, ValueError):
        raise OriginalGatewayError('employee_gateway_ticket_refused') from None
    if (not isinstance(envelope, dict) or envelope.get('ok') is not True
            or type(envelope.get('id')) is not int or envelope['id'] != 1
            or type(envelope.get('protocol')) is not int or envelope['protocol'] != 1):
        raise OriginalGatewayError('employee_gateway_ticket_refused')
    grant = envelope.get('result')
    if (not isinstance(grant, dict) or type(grant.get('runtime_protocol')) is not int
            or any(grant.get(key) != value for key, value in {
            'profile_id': endpoint.profile_id, 'instance_id': endpoint.instance_id,
            'runtime_protocol': endpoint.runtime_protocol,
    }.items()) or not isinstance(grant.get('ticket'), str) or not grant['ticket']):
        raise OriginalGatewayError('employee_gateway_ticket_refused')
    return grant['ticket']


@asynccontextmanager
async def connect_employee_gateway(profile: Path, endpoint, *, provider: str, issuer: str, user_id: str):
    """Dial the real origin-free native WebSocket as a verified company principal."""
    _load_engine_path()
    from gateway.session_identity import authenticated_subject
    from hermes_cli.gateway_client import GATEWAY_WS_PROTOCOL, gateway_ws_target
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    profile = profile.resolve()
    if (endpoint.control_home is not None or Path(endpoint.profile_id).resolve() != profile
            or not all(isinstance(value, str) and value.strip() for value in (provider, issuer, user_id))):
        raise OriginalGatewayError('invalid_employee_gateway_binding')
    # Bind to a verified current endpoint before sending a freshly minted ticket anywhere.
    current = await asyncio.to_thread(discover_employee_gateway, profile)
    if current != endpoint:
        raise OriginalGatewayError('employee_gateway_not_ready')
    subject = authenticated_subject({'provider': provider, 'issuer': issuer, 'user_id': user_id})
    ticket = await asyncio.to_thread(_request_employee_ticket, profile, endpoint, subject)
    url, protocols = gateway_ws_target(endpoint, ticket)
    async with AsyncExitStack() as stack:
        try:
            websocket = await stack.enter_async_context(connect(
                url, subprotocols=protocols, origin=None, proxy=None, open_timeout=10, max_size=8 * 1024 * 1024,
                logger=logging.Logger('harness.original_gateway_websocket', level=logging.WARNING),
            ))
        except (OSError, TimeoutError, ValueError, WebSocketException):
            raise OriginalGatewayError('employee_gateway_connect_failed') from None
        if websocket.subprotocol != GATEWAY_WS_PROTOCOL:
            raise OriginalGatewayError('employee_gateway_protocol_mismatch')
        yield websocket


class OriginalGateway:
    """The one original gateway process for every employee, started on first demand.

    Employees share its profile; the native session authority separates them by ticket
    subject. A crashed process is replaced on the next request, never in the background."""

    def __init__(self, settings=None, *, profile: Path | None = None, startup_timeout=45):
        from .native_hermes import original_profile_path

        profile = Path(profile or original_profile_path())
        if profile.is_symlink() or profile.parent.name != 'profiles':
            raise OriginalGatewayError('invalid_employee_gateway_binding')
        self.profile = profile.resolve()
        self.settings, self.startup_timeout = settings, startup_timeout
        self.child = self._launch_task = None
        self._closed = False

    async def acquire(self):
        if self._closed:
            raise OriginalGatewayError('original_gateway_closed')
        task = self._launch_task
        if task is not None and task.done() and (task.cancelled() or task.exception() is not None
                                                 or self.child is None or self.child.returncode is not None):
            task = self._launch_task = None
        if task is None:
            task = self._launch_task = asyncio.create_task(self._launch())
        return await asyncio.shield(task)

    async def _launch(self):
        if await asyncio.to_thread(discover_employee_gateway, self.profile) is not None:
            raise OriginalGatewayError('employee_gateway_already_owned')
        env = dict(os.environ)
        if self.settings is not None:
            env['HARNESS_ORIGINAL_MODEL_CONFIG'] = json.dumps({
                'provider': 'custom', 'default': self.settings.model,
                'base_url': self.settings.base_url, 'key_env': 'HARNESS_ORIGINAL_API_KEY',
            })
            env['HARNESS_ORIGINAL_API_KEY'] = self.settings.api_key.get_secret_value()
            if env.get('HARNESS_ORIGINAL_YIELD_TOOLS') == '1':
                env['HARNESS_ORIGINAL_BUSINESS_CONFIG'] = self.settings.model_dump_json(exclude={'api_key'})
        child = self.child = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'harness.original_gateway_worker', '--employee-home', str(self.profile),
            cwd=str(Path(__file__).resolve().parent.parent), env=env,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(self.startup_timeout):
                while child.returncode is None:
                    endpoint = await asyncio.to_thread(discover_employee_gateway, self.profile, expected_pid=child.pid)
                    if endpoint is not None:
                        return endpoint
                    await asyncio.sleep(.1)
                raise OriginalGatewayError('employee_gateway_exited')
        except BaseException:
            await self._stop(child)
            raise

    @staticmethod
    async def _stop(child):
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.terminate()
            try:
                await asyncio.wait_for(child.wait(), 10)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    child.kill()
        await child.wait()

    async def close(self):
        self._closed = True
        if self._launch_task is not None and not self._launch_task.done():
            self._launch_task.cancel()
            await asyncio.gather(self._launch_task, return_exceptions=True)
        if self.child is not None:
            await self._stop(self.child)


def run_employee_gateway(profile: Path) -> bool:
    profile = profile.resolve()
    if profile.parent.name != 'profiles':
        raise OriginalGatewayError('employee_home_must_be_named_profile')
    profile.mkdir(parents=True, mode=0o700, exist_ok=True)
    log_fd = os.open(profile / 'original-gateway-crash.log',
                     os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(log_fd, 'a', encoding='utf-8', buffering=1) as crash_log:
        # Original startup re-enables faulthandler with default stderr. Keep both
        # its file descriptor and Python's stream on the same per-employee log.
        os.dup2(crash_log.fileno(), 2)
        sys.stderr = crash_log
        faulthandler.enable(file=crash_log, all_threads=True)
        try:
            cwd = provision_original_profile(profile)
            os.environ['HERMES_HOME'] = str(profile)
            os.environ['TERMINAL_CWD'] = str(cwd)
            os.chdir(cwd)
            _load_engine_path()
            if os.environ.get('HARNESS_ORIGINAL_YIELD_TOOLS') == '1':
                # Business dependency imports belong to process startup, outside
                # the native plugin registration watchdog and every chat turn.
                from .tools.registry import native_domain_registry
                native_domain_registry()
            from gateway.config import GatewayConfig
            from gateway.run import start_gateway

            # No inherited platform adapters. The original runtime API opens
            # 127.0.0.1:0 itself and publishes its live endpoint over control.
            config = GatewayConfig(platforms={}, session_store_max_age_days=0)
            return asyncio.run(start_gateway(config=config, replace=False, force=False,
                                             idle_exit=False, verbosity=None))
        except Exception as exc:
            crash_log.write(f'Original gateway startup failed ({type(exc).__name__})\n')
            return False
        finally:
            faulthandler.disable()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    # Hermes pre-parses its own --profile from sys.argv, even on import.
    parser.add_argument('--employee-home', required=True, type=Path)
    args = parser.parse_args(argv)
    return 0 if run_employee_gateway(args.employee_home) else 1


if __name__ == '__main__':
    raise SystemExit(main())
