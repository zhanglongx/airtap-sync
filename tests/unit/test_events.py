from airtap_sync.core.events import Event, ExitCode, Outcome, exit_code_for


def _ev(outcome: Outcome) -> Event:
    return Event(
        side="office", subject="g/p refs/heads/main", action="fast-forward", outcome=outcome
    )


def test_no_events_is_ok() -> None:
    assert exit_code_for([]) == ExitCode.OK


def test_harmless_outcomes_are_ok() -> None:
    events = [_ev(Outcome.OK), _ev(Outcome.PLANNED), _ev(Outcome.SKIPPED)]
    assert exit_code_for(events) == ExitCode.OK


def test_conflict_and_attention_need_a_human() -> None:
    assert exit_code_for([_ev(Outcome.OK), _ev(Outcome.CONFLICT)]) == ExitCode.ATTENTION
    assert exit_code_for([_ev(Outcome.ATTENTION)]) == ExitCode.ATTENTION


def test_error_wins_over_conflict() -> None:
    events = [_ev(Outcome.CONFLICT), _ev(Outcome.ERROR), _ev(Outcome.OK)]
    assert exit_code_for(events) == ExitCode.ERROR
