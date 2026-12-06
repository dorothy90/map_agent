import asyncio

import pytest

from harness.evals.original_auth_probe import ProbeFailure
from harness.evals import original_proxy_probe as probe


def frame(sid, admission, kind='message.start', generation=1):
    return {'session_id': sid, 'admission_id': admission, 'execution_generation': generation,
            'type': kind, 'payload': {'text': 'live', 'admission_id': admission}}


def test_overlap_requires_both_current_admissions_before_either_completes():
    async def scenario():
        events = [(1., frame('a', 'old')), (2., frame('a', 'aa', generation=3)),
                  (3., frame('b', 'bb', generation=7))]
        observed = await probe.wait_for_overlap(events, [('a', 'aa'), ('b', 'bb')], .2)
        assert [(row['session_id'], row['admission_id'], row['execution_generation'])
                for row in observed] == [('a', 'aa', 3), ('b', 'bb', 7)]
        assert [row['observed_at'] for row in observed] == [2., 3.]
    asyncio.run(scenario())


@pytest.mark.parametrize('terminal_first', [True, False])
def test_fast_terminal_turn_is_not_reported_concurrent(terminal_first):
    async def scenario():
        events = [(1., frame('a', 'aa'))]
        if not terminal_first:
            events.append((2., frame('b', 'bb')))
        events.append((3., frame('a', 'aa', 'message.complete')))
        if terminal_first:
            events.append((4., frame('b', 'bb')))
        with pytest.raises(ProbeFailure, match='turn_finished_before_concurrency_check'):
            await probe.wait_for_overlap(events, [('a', 'aa'), ('b', 'bb')], .2)
    asyncio.run(scenario())


def test_overlap_waits_for_second_claim_and_ignores_stale_completion():
    async def scenario():
        events = [(1., frame('a', 'old', 'message.complete')), (2., frame('a', 'aa'))]
        async def second_claim():
            await asyncio.sleep(.02)
            events.append((3., frame('b', 'bb')))
        publisher = asyncio.create_task(second_claim())
        observed = await probe.wait_for_overlap(events, [('a', 'aa'), ('b', 'bb')], .2)
        await publisher
        assert len(observed) == 2
    asyncio.run(scenario())


def test_control_generation_length_is_operator_configurable():
    assert '4000' in probe.control_prompt(4000)
    assert '8000' in probe.control_prompt(8000)


@pytest.mark.parametrize('option,value', [('--control-sentences', '0'), ('--turns', '-1'), ('--timeout', '0')])
def test_invalid_probe_limits_fail_before_starting_resources(option, value):
    with pytest.raises(SystemExit) as exc:
        probe.main(['--scenario', 'interrupt', '--model', 'fixture', '--fixture', option, value])
    assert exc.value.code == 2


def test_steering_readiness_waits_only_for_the_target_claim_text():
    async def scenario():
        events = [(1., frame('a', 'aa')), (2., frame('b', 'bb', 'message.complete'))]
        async def text_arrives():
            await asyncio.sleep(.02)
            events.append((3., frame('a', 'aa', 'message.delta')))
        publisher = asyncio.create_task(text_arrives())
        observed = await probe.wait_for_overlap(events, [('a', 'aa')], .2, event_type='message.delta')
        await publisher
        assert observed[0]['event_type'] == 'message.delta'
        assert observed[0]['observed_at'] == 3.
    asyncio.run(scenario())
