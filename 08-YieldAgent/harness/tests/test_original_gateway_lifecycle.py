from harness.evals.original_lifecycle_probe import run_probe


def test_crashed_native_owner_fails_browser_and_restarts_only_on_next_request(tmp_path):
    evidence = run_probe(tmp_path)
    assert evidence['status'] == 'passed', evidence
    assert evidence['browser_close'] == {'code': 1013, 'reason': 'original_gateway_unavailable'}
    assert evidence['replacement_pid'] != evidence['crashed_pid']
    assert evidence['completed_after_restart']
    assert evidence['prior_input_count'] == evidence['replacement_input_count'] == 1
    assert evidence['projection_status_after_crash'] == 'unknown'
    assert evidence['projection_status_after_ack'] == 'terminal'
    assert evidence['projection_followup_status'] == 'completed'
    assert evidence['projection_run_ids_distinct']
    assert evidence['http_projection_status_after_crash'] == 'unknown'
    assert evidence['http_projection_run_count'] == 2
    assert evidence['http_start_retry_same_run']
    assert evidence['http_cancel_outcome'] in ('cancelled', 'interrupted')
    assert evidence['gateways_stopped']
