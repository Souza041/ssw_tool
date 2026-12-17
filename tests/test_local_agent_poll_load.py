from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from statistics import median
from threading import Barrier
from time import perf_counter

import pytest

from modules.local_agent.repository import LocalAgentRepository, _writer_slot


@pytest.mark.parametrize("agents", [1, 5, 10, 20])
def test_idle_poll_load_with_long_job(tmp_path, agents):
    base = datetime.now(timezone.utc)
    for refresh in (0, 15):
        repo = LocalAgentRepository(tmp_path / f"queue-{refresh}.sqlite3")
        job_id = repo.enqueue(task="system.ping", payload={}, now=base)
        job = repo.claim(agent_id="worker", capabilities={"system.ping"}, lease_seconds=60, now=base)
        lease = dict(agent_id="worker", job_id=job_id, lease_token=job["lease_token"])
        options = [dict(agent_id=f"idle-{i}", capabilities={"system.ping"}, lease_seconds=60,
                        idle_refresh_seconds=refresh) for i in range(agents)]
        for opts in options:
            repo.poll(**opts, now=base)
        barrier = Barrier(agents + 1)

        def idle(opts):
            barrier.wait(timeout=10)
            durations = []
            for tick in range(1, 9):
                started = perf_counter()
                assert repo.poll(**opts, now=base + timedelta(seconds=tick))["job"] is None
                durations.append(perf_counter() - started)
            return durations

        with ThreadPoolExecutor(max_workers=agents + 1) as pool:
            polls = [pool.submit(idle, opts) for opts in options]
            barrier.wait(timeout=10)
            for position in range(1, 1502):
                if position % 100 == 0 or position == 1501:
                    stamp = base + timedelta(seconds=position // 100)
                    repo.heartbeat(**lease, lease_seconds=60, progress_current=position,
                                   progress_total=1501, now=stamp)
                    repo.append_logs(**lease, entries=[{"level": "INFO", "message": "simulation"}], now=stamp)
            elapsed = sorted(t for poll in polls for t in poll.result(timeout=20))

        finish = base + timedelta(seconds=16)
        assert repo.complete(**lease, succeeded=True, result={"processed": 1501}, now=finish) == "SUCCEEDED"
        # The first response could have been lost after commit.
        assert repo.complete(**lease, succeeded=True, result={"processed": 1501}, now=finish) == "SUCCEEDED"
        with pytest.raises(LookupError):
            repo.complete(**lease, succeeded=True, result={"processed": 0}, now=finish)
        with pytest.raises(LookupError):
            repo.heartbeat(**lease, lease_seconds=60, now=finish)
        assert repo.get_job(job_id)["progress_current"] == 1501
        expected = base if refresh else base + timedelta(seconds=8)
        assert not repo.agent_online("idle-0", offline_seconds=10, now=expected + timedelta(seconds=11))
        print(f"agents={agents} refresh={refresh} polls={len(elapsed)} "
              f"p50={median(elapsed)*1000:.1f} p95={elapsed[int(.95*(len(elapsed)-1))]*1000:.1f} "
              f"p99={elapsed[int(.99*(len(elapsed)-1))]*1000:.1f} ms")


def test_idle_poll_skips_contended_writer_but_refreshes_changed_state(tmp_path):
    repo = LocalAgentRepository(tmp_path / "queue.sqlite3")
    options = dict(agent_id="agent", capabilities={"system.ping"}, lease_seconds=60,
                   idle_refresh_seconds=15)
    now = datetime.now(timezone.utc)
    repo.poll(**options, now=now)
    with _writer_slot(repo.database_path):
        assert repo.poll(**options, now=now + timedelta(seconds=5)) == {"job": None}
    job = repo.enqueue(task="system.ping", payload={}, now=now)
    assert repo.poll(**options, now=now + timedelta(seconds=5))["job"]["id"] == job


def test_unchanged_operational_profile_never_takes_writer_slot(tmp_path):
    repo = LocalAgentRepository(tmp_path / "profile.sqlite3")
    code = repo.create_pairing(identity_key="rod/alice", tasks=frozenset({"system.ping"}),
                               created_by="test", ttl_seconds=120)
    agent = repo.redeem_pairing(code=code, machine_name="alice-pc")
    ceiling = frozenset({"system.ping", "ssw.manual.incidentes_op930"})
    repo.sync_operational_profile(agent["agent_id"], ceiling)
    assert ceiling <= repo.dynamic_agent_tasks(agent_id=agent["agent_id"])
    # Um heartbeat pode chamar sync enquanto outro writer ocupa o banco.
    with _writer_slot(repo.database_path):
        repo.sync_operational_profile(agent["agent_id"], ceiling)
    assert repo.revoke_agent(agent["agent_id"])
    with _writer_slot(repo.database_path):
        repo.sync_operational_profile(agent["agent_id"], ceiling)
    assert repo.dynamic_agent_tasks(agent_id=agent["agent_id"]) is None


def test_long_external_sqlite_lock_does_not_block_idle_poll(tmp_path):
    import sqlite3
    from contextlib import closing

    repo = LocalAgentRepository(tmp_path / "queue.sqlite3")
    options = dict(agent_id="idle", capabilities={"system.ping"}, lease_seconds=60,
                   idle_refresh_seconds=15)
    repo.poll(**options)
    job_id = repo.enqueue(task="system.ping", payload={})
    job = repo.claim(agent_id="worker", capabilities={"system.ping"}, lease_seconds=60)
    lease = dict(agent_id="worker", job_id=job_id, lease_token=job["lease_token"])
    with closing(sqlite3.connect(repo.database_path)) as external:
        external.execute("BEGIN IMMEDIATE")
        assert repo.poll(**options) == {"job": None}
        with pytest.raises(sqlite3.OperationalError):
            repo.heartbeat(**lease, lease_seconds=60, progress_current=1)
        assert repo.poll(**options) == {"job": None}
        external.rollback()
    repo.heartbeat(**lease, lease_seconds=60, progress_current=1)
    assert repo.complete(**lease, succeeded=True) == "SUCCEEDED"
