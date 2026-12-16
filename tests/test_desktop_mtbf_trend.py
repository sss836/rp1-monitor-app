"""Chart payloads are bounded and scoped to validated, visible MTBF segments."""

from contextlib import closing

from test_mtbf_sync import PLAN, ROBOT, SEGMENT, run_events

from rp1_monitor import mtbf_sync as sync
from rp1_monitor.factory_store import FactoryStore


def test_trend_shows_real_checkpoints_only(tmp_path):
    with closing(FactoryStore(tmp_path)) as store:
        sync.ensure(store)
        sync.save_events(store, run_events(SEGMENT, minutes=17, end="normal"))
        view = sync.view(store, robot_id=ROBOT, plan_code=PLAN)
        trend = view["checkpoint_series"][SEGMENT]
        assert [(p["seconds"], p["observations"]) for p in trend] == [(n, n) for n in (300, 600, 900, 1020)]
        assert not sync.view(store, robot_id="other")["checkpoint_series"]
        assert not sync.view(store, plan_code="other")["checkpoint_series"]
        row = view["latest"]
        assert not sync._checkpoint_series(store, [dict(row, issues=["conflict"])])
        assert not sync._checkpoint_series(store, [dict(row, event_digest="outdated")])[SEGMENT]


def test_trend_bounds_large_histories_without_losing_total(tmp_path):
    with closing(FactoryStore(tmp_path)) as store:
        sync.ensure(store)
        sync.save_events(store, run_events(SEGMENT, minutes=625))
        view = sync.view(store, robot_id=ROBOT)
        points = view["checkpoint_series"][SEGMENT]
        assert len(points) == 120
        assert points[0]["seconds"] == 6 * 300
        assert points[-1]["seconds"] == view["latest"]["duration_seconds"] == 625 * 60
