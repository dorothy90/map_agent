"""Two employees on the one shared original gateway, through the company relay and REST."""
import json
from pathlib import Path


def test_two_employees_share_one_gateway_without_seeing_each_other(capsys):
    from harness.evals.original_auth_probe import main
    from harness.evals.original_proxy_probe import fixture_provider

    with fixture_provider() as provider:
        status = main(['--scenario', 'employee-isolation', '--mode', 'original', '--provider', 'custom',
                       '--model', 'fixture', '--base-url', provider, '--text', 'hello', '--timeout', '60'])
    evidence = json.loads(Path(capsys.readouterr().out.strip().splitlines()[-1]).read_text())
    assert status == 0, evidence
    # One gateway process served both employees.
    assert [row.get('role') for row in evidence['processes']].count('mongo') == 1
    assert len(evidence['processes']) == 2
    # B's real admission was refused to A (receipt, cancel, resume, list, events, downloads).
    assert evidence['victim_admission_id']
    assert evidence['victim_transcript_unchanged']
    assert evidence['reconnect'] == 'own_resumed_foreign_denied'
    # A's request for B's folder as cwd was ignored; each session runs in its owner's folder.
    cwds = evidence['session_cwds']
    assert cwds['a'] != cwds['b'] and Path(cwds['a']).parent == Path(cwds['b']).parent
    assert Path(cwds['a']).parent.name == 'original-work'
    # REST reads come from the original gateway (busy input mode from its profile config).
    assert evidence['rest_busy_input_mode'] == 'queue'
