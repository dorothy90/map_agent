import json
from pathlib import Path

import pytest

from harness.gateway.original_proxy import ProxyRefusal, validate


@pytest.mark.parametrize('operation', [{}, [], None, 'model', 'workspace'])
def test_proxy_rejects_non_metadata_mutations(operation):
    with pytest.raises(ProxyRefusal, match='invalid_params'):
        validate('session.mutate', {'session_id': 's', 'request_id': 'r', 'expected_revision': 1,
                                    'operation': operation, 'payload': {}})


@pytest.mark.parametrize('scenario', ['greeting', 'interrupt', 'busy'])
def test_real_proxy_network_and_original_controls(scenario, capsys):
    from harness.evals.original_proxy_probe import main
    status = main(['--scenario', scenario, '--model', 'fixture', '--fixture', '--turns', '2', '--timeout', '30'])
    output = capsys.readouterr().out.strip().splitlines()[-1]
    evidence = json.loads(Path(output).read_text())
    assert status == 0, evidence
    assert evidence['status'] == 'passed'
    assert evidence['managed_worker_executions'] == 0
    assert evidence['gateways_stopped']
    if scenario == 'greeting':
        assert len(evidence['turns']) == 2
        assert all(row['first_delta_seconds'] is not None for row in evidence['turns'])
        assert all(row['total_seconds'] >= row['first_delta_seconds'] for row in evidence['turns'])
    elif scenario == 'interrupt':
        assert len(evidence['concurrent_executions']) == 2
        assert {row['admission_id'] for row in evidence['concurrent_executions']} == set(evidence['concurrent_admissions'])
        assert all(row['execution_generation'] > 0 for row in evidence['concurrent_executions'])
        assert evidence['outcomes'] == {'a': 'interrupted', 'b': 'completed'}
        assert evidence['b_delta_after_interrupt']
    else:
        assert evidence['outcomes'] == ['completed'] * 3
        assert evidence['steer_outcome'] in ('steered', 'completed')
        assert evidence['queued_and_guidance_processed_once']
