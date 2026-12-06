import json
from pathlib import Path


def test_live_probe_keeps_operator_isolation_and_uses_owned_database(monkeypatch):
    from harness.config import SeatbeltIsolationSettings, Settings
    from harness.evals import original_yield_probe as probe

    isolation = SeatbeltIsolationSettings.model_construct(
        home=Path('/operator/home'), work_root=Path('/operator/home/work'),
        analysis_venv=Path('/operator/venv'), launcher=Path('/operator/launcher.py'))
    configured = Settings(timezone='UTC', tool_limit=7).model_copy(update={'isolation': isolation})
    monkeypatch.setattr(Settings, 'from_env', classmethod(lambda cls: configured))
    result = probe.probe_settings('mongodb://127.0.0.1:12345', fixture=False)
    assert result.model_dump(exclude={'mongo_uri', 'mongo_db'}) == configured.model_dump(
        exclude={'mongo_uri', 'mongo_db'})
    assert result.mongo_uri == 'mongodb://127.0.0.1:12345'
    assert result.mongo_db == 'original_proxy_probe'
    assert result.isolation is isolation


def test_live_probe_rejects_missing_isolation_configuration(monkeypatch):
    import pytest
    from harness.config import Settings
    from harness.evals import original_yield_probe as probe

    def missing(cls):
        raise ValueError('missing isolation configuration')

    monkeypatch.setattr(Settings, 'from_env', classmethod(missing))
    with pytest.raises(ValueError, match='missing isolation configuration'):
        probe.probe_settings('mongodb://127.0.0.1:12345', fixture=False)


def test_native_yield_tool_produces_owned_downloadable_artifact(tmp_path):
    from harness.evals.original_yield_probe import run_probe

    evidence = run_probe(tmp_path, fixture=True, text='Create the fixture wafer report.', timeout=60,
                         expect='artifact')
    assert evidence['status'] == 'passed', evidence
    assert evidence['tool_events']
    assert evidence['artifact_bytes'] > 0
    assert evidence['failures'] == []
    assert evidence['artifact_download_matches']
    assert evidence['business_observations']
    assert evidence['binding_reconciled_before_proxy_reply']
    assert evidence['managed_worker_executions'] == 0
    assert evidence['gateways_stopped']
    assert json.loads((Path(tmp_path) / 'evidence.json').read_text())['status'] == 'passed'


def _turn(**changes):
    from harness.evals.original_yield_probe import TurnEvidence
    base = dict(outcome='completed', tool_events=['tool.start', 'tool.complete'],
                observations=[{'tool_name': 'read_result', 'status': 'success', 'effect': 'read',
                               'result_id': 'r1', 'artifact_refs': []}],
                run_view_result_ids={'r1'}, answer_text='The yield is 85%.', answer_artifact_issues=[])
    return TurnEvidence(**{**base, **changes})


def test_verdict_passes_text_answer_without_artifacts():
    from harness.evals.original_yield_probe import verdict
    assert verdict(_turn(), 'text') == []


def test_verdict_requires_an_artifact_only_when_expected():
    from harness.evals.original_yield_probe import verdict
    assert verdict(_turn(), 'artifact') == ['yield_artifact_missing']


def test_verdict_records_but_does_not_fail_unrequested_artifacts():
    from harness.evals.original_yield_probe import verdict
    turn = _turn(observations=[{'tool_name': 'read_result', 'status': 'success', 'effect': 'read',
                                'result_id': 'r1', 'artifact_refs': [{'artifact_id': 'x'}]}])
    assert verdict(turn, 'text') == []
    assert verdict(turn, 'artifact') == []


def test_verdict_passes_a_completed_empty_read():
    from harness.evals.original_yield_probe import verdict
    turn = _turn(observations=[{'tool_name': 'query_db', 'status': 'empty', 'effect': 'read',
                                'result_id': 'r1', 'artifact_refs': []}],
                 answer_text='No measurements were recorded today.')
    assert verdict(turn, 'text') == []


def test_verdict_failure_codes():
    from harness.evals.original_yield_probe import verdict
    assert verdict(_turn(outcome='interrupted'), 'text') == ['native_yield_turn_not_completed']
    assert verdict(_turn(answer_text='  '), 'text') == ['answer_text_empty']
    assert verdict(_turn(tool_events=['tool.start', 'tool.start', 'tool.complete']), 'text') == [
        'native_tool_events_unpaired']
    assert verdict(_turn(tool_events=[]), 'text') == ['native_tool_events_unpaired']
    assert verdict(_turn(answer_artifact_issues=['invented link']), 'text') == ['answer_artifact_link_unresolved']
    assert verdict(_turn(run_view_result_ids={'other'}), 'text') == ['business_read_projection_missing']
    no_read = [{'tool_name': 'x', 'status': 'success', 'effect': 'artifact', 'result_id': 'r1', 'artifact_refs': []}]
    assert verdict(_turn(observations=no_read), 'text') == ['read_observation_missing']
    failed_read = [{'tool_name': 'x', 'status': 'error', 'effect': 'read', 'result_id': 'r1', 'artifact_refs': []}]
    assert verdict(_turn(observations=failed_read), 'text') == ['read_observation_missing']
    assert verdict(_turn(observations=no_read), 'text', require_read=False) == []


def test_verdict_checks_kernel_sandbox_against_configured_backend():
    from harness.evals.original_yield_probe import verdict
    kernel = [{'tool_name': 'execute_code', 'status': 'success', 'effect': 'artifact', 'result_id': 'r1',
               'artifact_refs': [{'artifact_id': 'x'}], 'sandbox': 'sandbox-exec'}]
    assert verdict(_turn(observations=kernel), 'artifact', require_read=False,
                   expected_sandbox='sandbox-exec') == []
    assert verdict(_turn(observations=kernel), 'artifact', require_read=False,
                   expected_sandbox='appcontainer') == ['kernel_sandbox_unverified']


def test_expected_sandbox_follows_the_configured_isolation_type():
    from harness.config import LocalIsolationSettings, SeatbeltIsolationSettings, WindowsIsolationSettings
    from harness.evals.original_yield_probe import expected_sandbox
    assert expected_sandbox(SeatbeltIsolationSettings.model_construct()) == 'sandbox-exec'
    assert expected_sandbox(LocalIsolationSettings.model_construct()) == 'bwrap'
    assert expected_sandbox(WindowsIsolationSettings.model_construct()) == 'appcontainer'


def test_fixture_text_answer_passes_with_expect_text(tmp_path):
    from harness.evals.original_yield_probe import run_probe

    evidence = run_probe(tmp_path, fixture=True, text='Summarize the fixture result.', timeout=60, expect='text')
    assert evidence['status'] == 'passed', evidence
    assert evidence['expect'] == 'text'
    assert evidence['failures'] == []
    assert evidence['answer_text']
    assert evidence['unrequested_artifacts'] == 0
    assert evidence['grounding']['verdict'] == 'not_run'
    assert {row['effect'] for row in evidence['business_observations']} == {'read'}


def test_cli_defaults_to_text_expectation(monkeypatch, tmp_path):
    from harness.evals import original_yield_probe as probe
    seen = {}
    monkeypatch.setattr(probe, 'run_probe', lambda root, **kw: seen.update(kw) or {'status': 'passed'})
    monkeypatch.setattr('sys.argv', ['probe'])
    assert probe.main() == 0
    assert seen['expect'] == 'text'
