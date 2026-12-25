import datetime
import tempfile
from pathlib import Path

import pytest
from axiomant.config import AppConfig, QueueConfig
from axiomant.database import Database
from axiomant.dispatcher import TicketQueueDispatcher


def test_ticket_lifecycle():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        t = db.create_ticket('proj','Test','desc')
        assert t.status=='draft'
        db.update_ticket_status(t.id,'proj','ready')
        t2=db.get_ticket(t.id,'proj')
        assert t2.status=='ready'
        with pytest.raises(ValueError):
            db.update_ticket_status(t.id,'proj','done')

def test_queue_start_stop():
    from axiomant.dispatcher import TicketQueueDispatcher
    from axiomant.config import AppConfig
    from axiomant.database import Database
    from pathlib import Path
    import tempfile
    cfg=AppConfig()
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        dq = TicketQueueDispatcher(db, cfg)
        assert dq.is_running() is False
        dq.start()
        assert dq.is_running() is True
        dq.stop(cancel_current=True)
        assert dq.is_running() is False


def make_dispatcher(tmp_path, work_hours=(9, 17), model='m-default', poll_interval=60.0):
    from axiomant.catalog import ModelSpec
    cfg = AppConfig()
    cfg.llm.model = model
    cfg.catalog = [ModelSpec(id=model, exclusive=True)]
    db = Database(Path(tmp_path))
    return TicketQueueDispatcher(db, cfg, work_hours=work_hours, poll_interval=poll_interval), db


def test_queue_window_normal_and_wrapping():
    with tempfile.TemporaryDirectory() as day_td, tempfile.TemporaryDirectory() as night_td:
        dq, _ = make_dispatcher(day_td, work_hours=(9, 17))
        assert dq.is_queue_window(_at_hour(10)) is True
        assert dq.is_queue_window(_at_hour(8)) is False
        assert dq.is_queue_window(_at_hour(17)) is False  # end is exclusive
        night, _ = make_dispatcher(night_td, work_hours=(22, 6))  # wraps midnight
        assert night.is_queue_window(_at_hour(23)) is True
        assert night.is_queue_window(_at_hour(2)) is True
        assert night.is_queue_window(_at_hour(12)) is False


def _at_hour(hour):
    base = datetime.datetime(2026, 1, 1, hour, 0, 0)
    return base


def test_dispatch_respects_window(monkeypatch):
    """No claims outside the work window unless manually started."""
    import axiomant.dispatcher as dispatcher_mod
    with tempfile.TemporaryDirectory() as td:
        dq, db = make_dispatcher(td, work_hours=(9, 17))
        dq.start()
        t = db.create_ticket('p', 't', 'd')
        db.update_ticket_status(t.id, 'p', 'ready')
        # Pin only the dispatcher module's clock: swap its datetime class for
        # one whose now() returns a fixed 23h moment.
        real_dt = datetime.datetime

        class _StubDateTime:
            # A plain stand-in (not a datetime subclass): the dispatcher only
            # needs ``datetime.datetime.now()`` to return a fixed hour.
            @staticmethod
            def now(tz=None):
                return real_dt(2026, 1, 1, 23)

        # The dispatcher's module-level name "datetime" refers to the stdlib
        # module; replace it with a stub exposing datetime.now and timezone.
        real_timezone = datetime.timezone

        class _StubNamespace:
            datetime = _StubDateTime
            timezone = real_timezone

        monkeypatch.setattr(dispatcher_mod, 'datetime', _StubNamespace())
        assert dq.is_queue_window() is False
        assert dq.dispatch_one('p') is None  # window blocks automatic claims
        # Manual start overrides the window explicitly.
        dq.start(allow_outside_window=True)
        claimed = dq.dispatch_one('p')
        assert claimed is not None and claimed.id == t.id


def test_exclusive_model_blocks_second_claim():
    with tempfile.TemporaryDirectory() as td:
        dq, db = make_dispatcher(td)
        dq.start(allow_outside_window=True)
        t1 = db.create_ticket('p', 't1', 'd')
        db.update_ticket_status(t1.id, 'p', 'ready')
        claimed = dq.dispatch_one('p')
        assert claimed is not None and claimed.id == t1.id
        t2 = db.create_ticket('p', 't2', 'd')
        db.update_ticket_status(t2.id, 'p', 'ready')
        assert dq.dispatch_one('p') is None  # model already busy
        dq.release(claimed, dq.cfg.llm.model)
        claimed2 = dq.dispatch_one('p')
        assert claimed2 is not None and claimed2.id == t2.id


def test_stop_after_current_pauses_on_release():
    with tempfile.TemporaryDirectory() as td:
        dq, db = make_dispatcher(td)
        dq.start(allow_outside_window=True)
        t = db.create_ticket('p', 't', 'd')
        db.update_ticket_status(t.id, 'p', 'ready')
        claimed = dq.dispatch_one('p')
        assert claimed is not None
        dq.stop(cancel_current=False)
        t2 = db.create_ticket('p', 't2', 'd')
        db.update_ticket_status(t2.id, 'p', 'ready')
        assert dq.dispatch_one('p') is None  # nothing new while stopping
        dq.release(claimed, '')
        assert dq.is_running() is False
        assert dq.dispatch_one('p') is None


def test_cancel_current_frees_exclusive_lock():
    with tempfile.TemporaryDirectory() as td:
        dq, db = make_dispatcher(td)
        dq.start(allow_outside_window=True)
        t = db.create_ticket('p', 't', 'd')
        db.update_ticket_status(t.id, 'p', 'ready')
        claimed = dq.dispatch_one('p')
        assert claimed is not None
        dq.stop(cancel_current=True)
        assert dq.current_ticket is None
        assert dq.active_model_uses == {}
        assert dq.is_running() is False


def test_queue_next_tool_claims_atomically():
    from axiomant.context_tools import execute_ticket_tool
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        low = db.create_ticket('p', 'low prio', '', priority=1)
        high = db.create_ticket('p', 'high prio', '', priority=5)
        for t in (low, high):
            db.update_ticket_status(t.id, 'p', 'ready')
        text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db)
        assert ok and high.id in text
        assert db.get_ticket(high.id, 'p').status == 'running'
        text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db)
        assert ok and low.id in text
        text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db)
        assert ok and text == 'No ready tickets'


def test_ticket_description_update():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        t = db.create_ticket('p', 't', 'old')
        db.update_ticket_description(t.id, 'p', 'new desc')
        assert db.get_ticket(t.id, 'p').description == 'new desc'


def test_ticket_status_transitions():
    """Only documented transitions are allowed; done is final."""
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        t = db.create_ticket('p', 't', 'd')
        db.update_ticket_status(t.id, 'p', 'ready')
        db.update_ticket_status(t.id, 'p', 'running')
        db.update_ticket_status(t.id, 'p', 'review')
        db.update_ticket_status(t.id, 'p', 'done')
        with pytest.raises(ValueError):
            db.update_ticket_status(t.id, 'p', 'ready')
        with pytest.raises(ValueError):
            db.update_ticket_status(t.id, 'p', 'nonsense')


def test_queue_settings_roundtrip():
    from axiomant.config_io import save_queue_settings, save_setting, find_setting
    from axiomant.config import QueueConfig
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'config.toml'
        path.write_text('[llm]\nmodel = "m"\n')
        q = QueueConfig(enabled=True, start_hour=10, end_hour=22, poll_interval=15.0)
        save_queue_settings(path, q)
        text = path.read_text()
        assert 'enabled = true' in text and 'start_hour = 10' in text
        # individual settings are registered too
        assert find_setting('queue.enabled') is not None
        assert find_setting('queue.poll_interval') is not None
        spec = find_setting('queue.start_hour')
        save_setting(path, spec, 8)
        assert 'start_hour = 8' in path.read_text()


def test_queue_config_validation_rejects_bad_hours():
    from axiomant.config_io import apply_setting
    from axiomant.config import AppConfig
    cfg = AppConfig()
    with pytest.raises(ValueError):
        apply_setting(cfg, 'queue.start_hour', '24')
    apply_setting(cfg, 'queue.poll_interval', '30')
    assert cfg.queue.poll_interval == 30.0


def test_load_config_reads_queue_section(monkeypatch):
    from axiomant.config import load_config
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / 'config.toml'
        path.write_text('[queue]\nenabled = true\nstart_hour = 8\nend_hour = 20\npoll_interval = 45\n')
        monkeypatch.setenv('AXIOMANT_CONFIG', str(path))
        cfg = load_config()
        assert cfg.queue.enabled is True
        assert cfg.queue.start_hour == 8
        assert cfg.queue.end_hour == 20
        assert cfg.queue.poll_interval == 45.0


def test_web_actions_via_action_dispatch():
    """The ticket op reaches web_controls.ticket_actions and validates input."""
    from axiomant.web_controls import ticket_actions
    class FakeWs:
        def __init__(self, db):
            self.store = type('S', (), {'db': db})()
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        t = db.create_ticket('p', 't', 'd')
        db.update_ticket_status(t.id, 'p', 'ready')
        ws = FakeWs(db)
        result = ticket_actions(ws, {'action': 'list', 'project': 'p'})
        assert result['tickets'][0]['id'] == t.id
        result = ticket_actions(ws, {'action': 'update_status', 'id': t.id,
                                     'project': 'p', 'status': 'running'})
        assert result['ok'] and result['status'] == 'running'
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'nope'})
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'list'})  # missing project
