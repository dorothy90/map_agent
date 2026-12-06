def test_completed_native_conversation_replays_after_browser_reload(tmp_path):
    from harness.evals.original_yield_probe import run_probe

    evidence = run_probe(tmp_path, fixture=True, text='Create the fixture wafer report.', timeout=60,
                         scenario='reload')
    assert evidence['status'] == 'passed', evidence
    replay = evidence['reload']
    assert replay['listed_feeds'] == ['live']
    assert replay['user_text_replayed'] is True
    assert replay['tool_rows'] == ['read_result']
    assert replay['answer_artifact_href'].startswith('/harness/artifacts/')
    assert replay['answer_artifact_download_matches'] is True
    assert replay['session_observation_artifact'] is True
    assert replay['result_table_page_complete'] is True
    assert type(replay['answer_duration_s']) is int and replay['answer_duration_s'] >= 1


def test_queued_and_steered_bubbles_replay_after_reconnect(capsys):
    """A fresh browser connection (page refresh) shows the queued prompt and the steer guidance once each,
    as the user's own words, from the native transcript alone (no carryover_id/carryover_text)."""
    import json
    from pathlib import Path
    from harness.evals.original_proxy_probe import QUEUED_TEXT, STEER_TEXT, main

    status = main(['--scenario', 'busy', '--model', 'fixture', '--fixture', '--timeout', '30'])
    evidence = json.loads(Path(capsys.readouterr().out.strip().splitlines()[-1]).read_text())
    assert status == 0, evidence
    replay = evidence['reconnect_replay']
    assert replay['user_texts'].count(QUEUED_TEXT) == 1
    assert replay['user_texts'].count(STEER_TEXT) == 1
    if evidence['steer_outcome'] == 'completed':
        # The console hydrates raw rows: an unsteered guidance prompt is a plain user row.
        raw = [row['content'] for row in replay['raw_user_rows']]
        assert raw.count(QUEUED_TEXT) == 1 and raw.count(STEER_TEXT) == 1
    expected_kind = 'steer' if evidence['steer_outcome'] == 'steered' else None
    assert replay['steer_display_kind'] == expected_kind
    assert not any('carryover' in key for key in replay['row_keys'])


def test_resume_projects_turn_duration_from_native_row_timestamps():
    """Old history put whole-turn duration_s on the final answer; native rows only carry timestamps."""
    from harness.gateway.original_proxy import project_turn_durations

    rows = [{'role': 'user', 'content': 'q1', 'timestamp': 100.0},
            {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 't'}], 'timestamp': 101.0},
            {'role': 'tool', 'content': '{}', 'tool_call_id': 't', 'timestamp': 103.0},
            {'role': 'user', 'content': 'steer', 'display_kind': 'steer', 'timestamp': 104.0},
            {'role': 'assistant', 'content': 'a1', 'timestamp': 112.6},
            {'role': 'user', 'content': 'q2', 'timestamp': 200.0},
            {'role': 'assistant', 'content': 'a2', 'timestamp': 200.2},
            {'role': 'user', 'content': 'q3'},
            {'role': 'assistant', 'content': 'a3', 'timestamp': 300.0}]
    projected = project_turn_durations(rows)
    assert [row.get('duration_s') for row in projected] == [None, None, None, None, 13, None, 1, None, None]
    assert all('duration_s' not in row for row in rows)


def test_generated_title_arrives_late_and_manual_title_wins(capsys):
    """The console shows the native auto title once generated (late session.info), never over a manual rename."""
    import json
    from pathlib import Path
    from harness.evals.original_proxy_probe import MANUAL_TITLE, main

    status = main(['--scenario', 'greeting', '--model', 'fixture', '--fixture', '--turns', '1', '--timeout', '30'])
    evidence = json.loads(Path(capsys.readouterr().out.strip().splitlines()[-1]).read_text())
    assert status == 0, evidence
    titles = evidence['titles']
    assert titles['generated'] == 'Probe'
    assert titles['live_session_info_event'] is True
    assert titles['relisted'] == 'Probe'
    assert titles['manual_after_turn'] == MANUAL_TITLE


def test_pending_clarify_replays_after_reconnect_and_answers(tmp_path):
    """A clarify asked by the native model survives a page refresh and is answered from the new connection."""
    from harness.evals.original_yield_probe import run_probe

    evidence = run_probe(tmp_path, fixture=True, text='Which threshold should the report use?', timeout=60,
                         scenario='clarify')
    assert evidence['status'] == 'passed', evidence
    clarify = evidence['clarify']
    assert clarify['live_request_event'] is True
    assert clarify['replayed_prompt_kinds'] == ['clarify']
    assert clarify['replayed_question'] == 'Which threshold?'
    assert clarify['outcome'] == 'completed'
    assert clarify['answer_reached_model'] is True


def test_pending_approval_replays_after_reconnect_and_answers(tmp_path):
    """A tool a plugin escalates to the original approval gate stays pending across a page refresh
    and is approved from the new connection, like clarify."""
    from harness.evals.original_yield_probe import APPROVAL_REASON, run_probe

    evidence = run_probe(tmp_path, fixture=True, text='Create the fixture wafer report.', timeout=60,
                         scenario='approval')
    assert evidence['status'] == 'passed', evidence
    approval = evidence['approval']
    assert approval['replayed_prompt_kinds'] == ['approval']
    assert approval['replayed_description'] == APPROVAL_REASON
    assert 'once' in approval['replayed_choices'] and 'deny' in approval['replayed_choices']
    assert approval['reply_status'] == 'resolved'
    assert approval['outcome'] == 'completed'
    assert approval['tool_ran_after_approval'] is True


def test_mid_turn_steer_joins_the_running_native_turn(tmp_path):
    """Original busy-input steer (session_busy_controls.correct -> agent.steer): text sent while the
    native turn is in flight is accepted for that generation, delivered after the next tool result as a
    display_kind=steer user row inside the same turn, and seen by the model before its final answer."""
    from harness.evals.original_yield_probe import STEER_TEXT, run_probe

    evidence = run_probe(tmp_path, fixture=True, text='Create the fixture wafer report.', timeout=60,
                         scenario='steer')
    assert evidence['status'] == 'passed', evidence
    steer = evidence['steer']
    assert steer['reply_status'] == 'queued'
    assert steer['reply_generation'] == steer['running_generation']
    assert steer['outcome'] == 'completed'
    assert steer['admissions'] == 1
    assert steer['model_saw_steer_after_tool'] is True
    assert steer['raw_roles'] == ['user', 'assistant', 'tool', 'user', 'assistant']
    assert steer['steer_row_display_kind'] == 'steer'
    assert sum(STEER_TEXT in text for text in steer['raw_user_texts']) == 1
    assert type(steer['answer_duration_s']) is int


def test_busy_interrupt_redirects_the_running_native_turn(tmp_path):
    """Original interrupt busy mode (config busy=interrupt, session_busy_controls.correct verb=redirect ->
    agent.redirect): text sent while the native model request is in flight corrects the same generation
    in place, as a user row the model sees, with no cancelled run and no second prompt.submit admission."""
    from harness.evals.original_yield_probe import REDIRECT_TEXT, run_probe

    evidence = run_probe(tmp_path, fixture=True, text='Create the fixture wafer report.', timeout=60,
                         scenario='redirect')
    assert evidence['status'] == 'passed', evidence
    redirect = evidence['redirect']
    assert redirect['busy_mode'] == 'interrupt'
    assert redirect['reply_status'] == 'redirected'
    assert redirect['reply_generation'] == redirect['running_generation']
    assert redirect['outcome'] == 'completed'
    assert redirect['admissions'] == 1
    assert redirect['model_saw_redirect'] is True
    assert sum(REDIRECT_TEXT in text for text in redirect['raw_user_texts']) == 1
