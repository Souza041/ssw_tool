import re

from web.jobs import Job, add_log


def test_remote_log_has_one_display_time_and_both_instants():
    job = Job("remote-log")
    add_log(job, "[12:00:00] [XML] Baixando", event_at="2026-12-16T15:00:00+00:00",
            received_at="2026-12-16T15:00:02+00:00")
    line = job.logs.get_nowait()
    assert re.fullmatch(r"\[\d{2}:\d{2}:\d{2}\] \[XML\] Baixando", line)
    assert job.log_events == [{
        "event_at": "2026-12-16T15:00:00+00:00",
        "received_at": "2026-12-16T15:00:02+00:00",
        "message": "[XML] Baixando",
    }]
