"""--schedule logs the time it really fires; --checkpoint is a warned no-op."""
import time

import pytest

import config
import main


class _Stop(Exception):
    pass


@pytest.fixture
def kolkata(monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_schedule_logs_local_time_with_offset(monkeypatch, kolkata):
    import schedule

    schedule.clear()
    lines: list[str] = []
    monkeypatch.setattr(main.log, "info", lambda msg, *args: lines.append(msg % args))
    monkeypatch.setattr(config.settings, "SCHEDULE_TIME", "06:00")
    monkeypatch.setattr(main, "run_once", lambda domains=None: {})
    monkeypatch.setattr(main, "run_due_revocations", lambda: [])

    def _stop(_seconds):
        raise _Stop

    monkeypatch.setattr(time, "sleep", _stop)
    try:
        with pytest.raises(_Stop):
            main.run_scheduled()
    finally:
        schedule.clear()

    assert "Scheduling daily certificate check at 06:00 host local time" in lines
    next_run = [line for line in lines if line.startswith("Next scheduled run: ")]
    assert len(next_run) == 1
    assert next_run[0].endswith("T06:00:00+05:30")
    assert not any("UTC" in line for line in lines)


def test_checkpoint_flag_still_runs_and_warns(monkeypatch):
    runs: list = []
    warnings: list[str] = []
    monkeypatch.setattr("sys.argv", ["main.py", "--once", "--checkpoint"])
    monkeypatch.setattr(main, "run_once", lambda domains=None: runs.append(domains) or {})
    monkeypatch.setattr(main.log, "warning", lambda msg, *args: warnings.append(msg))

    main.main()

    assert runs == [None]
    assert any("--checkpoint is deprecated" in w for w in warnings)
