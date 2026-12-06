"""Behavior checks against the pinned original extension APIs."""

import pytest


@pytest.fixture(scope='module')
def evidence(tmp_path_factory):
    from harness.evals.original_extension_probe import run_probe

    return run_probe(tmp_path_factory.mktemp('extension-contracts'))


def test_original_discovers_override_and_preserves_handler_across_native_turns(evidence):
    session = evidence['sessions']
    assert session['cache_reused']
    assert session['queued']
    assert session['overlapped']
    assert len(set(session['session_ids'])) == 3
    assert all(evidence['tools'].values())


def test_original_policies_block_but_middleware_errors_skip(evidence):
    middleware = evidence['middleware']
    assert middleware['before_next_physical_sends'] == 1
    assert middleware['before_next_context_missing']
    assert middleware['denied_physical_sends'] == 0
    assert middleware['denial_attempts'] == 1
    assert middleware['denial_failed_receipt']
    assert evidence['hooks'] == {'exception_blocked': True, 'timeout_blocked': True}


def test_counted_retries_and_public_origin_limits(evidence):
    middleware = evidence['middleware']
    assert middleware['native_retry_headers'] == ['0', '0']
    assert middleware['fixture_sdk_retry_headers'] == ['0', '1']
    assert middleware['fixture_sdk_retry_single_origin']
    attribution = evidence['attribution']
    assert attribution['physical_sends_joined']
    assert attribution['delayed_title_kept_origin_via_runtime']
    assert attribution['compaction_has_no_origin']
    assert attribution['delegate_observes_child_identity']


def test_background_delivery_requires_stable_native_receipt(evidence):
    assert all(evidence['background'].values())
