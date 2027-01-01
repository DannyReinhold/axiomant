import datetime
import tempfile
import time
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


def test_cancel_current_releases_only_after_claim_release():
    with tempfile.TemporaryDirectory() as td:
        dq, db = make_dispatcher(td)
        dq.start(allow_outside_window=True)
        t = db.create_ticket('p', 't', 'd')
        db.update_ticket_status(t.id, 'p', 'ready')
        claimed = dq.dispatch_one('p')
        assert claimed is not None
        dq.stop(cancel_current=True)
        # Scheduler pauses immediately; the workspace releases the claim only
        # after cancelling and joining the actual turn.
        assert dq.current_ticket == claimed
        assert dq.active_model_uses
        assert dq.is_running() is False
        assert dq.dispatch_one('p') is None
        dq.release(claimed, dq.cfg.llm.model)
        assert dq.current_ticket is None
        assert dq.active_model_uses == {}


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
    import threading
    from axiomant.web_controls import ticket_actions
    from axiomant.dispatcher import TicketQueueDispatcher
    from axiomant.config import AppConfig as _AppConfig

    class FakeWs:
        def __init__(self, db, cfg):
            self.store = type('S', (), {'db': db})()
            self.cfg = cfg
            self.lock = threading.RLock()
            self.ticket_claims = {}
            self.ticket_queue = TicketQueueDispatcher(db, cfg)

    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        cfg = _AppConfig()
        t = db.create_ticket('p', 't', 'd')
        db.update_ticket_status(t.id, 'p', 'ready')
        ws = FakeWs(db, cfg)
        result = ticket_actions(ws, {'action': 'list', 'project': 'p'})
        assert result['tickets'][0]['id'] == t.id
        # 'running' is owned by the queue worker; the UI may not set it.
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'update_status', 'tid': t.id,
                                'project': 'p', 'status': 'running'})
        result = ticket_actions(ws, {'action': 'update_status', 'tid': t.id,
                                     'project': 'p', 'status': 'needs-human',
                                     'blocked_reason': 'waiting for input'})
        assert result['ok'] and result['status'] == 'needs-human'
        result = ticket_actions(ws, {'action': 'update_status', 'tid': t.id,
                                     'project': 'p', 'status': 'ready'})
        assert result['ok'] and result['status'] == 'ready'
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'nope'})
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'list'})  # missing project
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'create', 'project': 'p', 'title': ''})
        created = ticket_actions(ws, {'action': 'create', 'project': 'p',
                                      'title': 'from web', 'priority': 2})
        assert created['ticket']['status'] == 'draft' and created['ticket']['priority'] == 2


# ------------------------------------------------------------------ e2e (web)


def _e2e_cfg(tmp_path):
    cfg = AppConfig(chat_dir=tmp_path / 'chats', reminders_dir=tmp_path / 'reminders',
                    config_path=tmp_path / 'config.toml', projects_dir=tmp_path / 'projects')
    cfg.reminders.enabled = False
    cfg.llm.model = 'e2e'
    cfg.queue.enabled = True
    cfg.queue.poll_interval = 1.0
    cfg.project_auto.enabled = False
    cfg.titles.mode = 'never'
    return cfg


def test_web_ticket_lifecycle_end_to_end(tmp_path):
    """Full flow: DB -> CLI -> web API -> exclusive claim -> finish."""
    import io
    from rich.console import Console
    from starlette.testclient import TestClient

    from axiomant.ui import InteractiveApp
    from axiomant.web import Workspace, create_app

    token = 'e' * 48
    auth = {'Authorization': 'Bearer ' + token}
    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, None)
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('demo', str(proj_dir))
        t = ws.store.db.create_ticket('demo', 'Fix the thing', 'details here', priority=3)
        ws.store.db.update_ticket_status(t.id, 'demo', 'ready')

        # -- web API: list, detail, config, update (all previously crashing paths)
        app = create_app(ws, token)
        with TestClient(app, headers=auth) as browser:
            listed = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'list',
                                                 'project': 'demo'}).json()
            assert listed['tickets'][0]['id'] == t.id and listed['tickets'][0]['status'] == 'ready'

            detail = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'detail',
                                                'project': 'demo', 'tid': t.id}).json()
            assert detail['ticket']['description'] == 'details here'

            conf = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'queue_status'}).json()
            assert conf['running'] is True and conf['current'] is None

            upd = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'update_description',
                                             'project': 'demo', 'tid': t.id, 'description': 'new'}).json()
            assert upd == {'ok': True}
            assert ws.store.db.get_ticket(t.id, 'demo').description == 'new'

            bad = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'update_status',
                                             'project': 'demo', 'tid': t.id, 'status': 'done'})
            assert bad.status_code == 400  # invalid transition rejected as 400

            conf_set = browser.post('/api', json={'id': '', 'op': 'ticket',
                                                  'action': 'queue_config_set',
                                                  'start_hour': 8, 'end_hour': 20,
                                                  'poll_interval': 30}).json()
            assert conf_set['enabled'] is True and conf_set['start_hour'] == 8
            assert conf_set['end_hour'] == 20 and conf_set['poll_interval'] == 30.0
            assert 'claim_timeout' in conf_set
            assert ws.ticket_queue.poll_interval == 30.0

            # The UI panel shape: queue_status carries config + window flag.
            status = browser.post('/api', json={'id': '', 'op': 'ticket',
                                                'action': 'queue_status'}).json()
            assert status['config']['poll_interval'] == 30.0
            assert isinstance(status['window_open'], bool)

            # Tickets created through the web UI land in draft and can be
            # moved forward with a validated transition.
            created = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'create',
                                                 'project': 'demo', 'title': 'web created',
                                                 'description': 'd', 'priority': 1}).json()
            assert created['ticket']['status'] == 'draft'
            moved = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'update_status',
                                               'project': 'demo', 'tid': created['ticket']['id'],
                                               'status': 'ready'}).json()
            assert moved == {'ok': True, 'status': 'ready'}

            # Manual 'running' is rejected (worker-owned status).
            rejected = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'update_status',
                                                  'project': 'demo', 'tid': t.id, 'status': 'running'})
            assert rejected.status_code == 400

            stopped = browser.post('/api', json={'id': '', 'op': 'ticket', 'action': 'queue_stop',
                                                 'cancel_current': True}).json()
            assert stopped['running'] is False
            ws.ticket_queue.start(allow_outside_window=True)
    finally:
        ws.close()

    # -- CLI: /tickets and /ticket are registered and work
    ui_cfg = _e2e_cfg(tmp_path / 'ui')
    ui_cfg.projects_dir = tmp_path / 'projects'
    ui = InteractiveApp(ui_cfg, None)
    ui.console = Console(file=io.StringIO(), width=120)
    ui.chat = ui.store.draft()
    ui.store.db.add_project('cli', str(proj_dir))
    tk = ui.store.db.create_ticket('cli', 'CLI ticket', 'cli desc')
    ui.store.db.update_ticket_status(tk.id, 'cli', 'ready')
    ui.chat.project = 'cli'
    ui.store.save(ui.chat)

    ui._handle_command('/tickets')
    out = ui.console.file.getvalue()
    assert tk.id[:8] in out and 'CLI ticket' in out

    ui._handle_command(f'/ticket {tk.id} running')
    out = ui.console.file.getvalue()
    assert f'{tk.id[:8]} -> running' in out

    # Invalid transition surfaces the state machine error.
    ui._handle_command(f'/ticket {tk.id} draft')
    out = ui.console.file.getvalue()
    assert 'Invalid ticket transition' in out

    ui._handle_command(f'/ticket {tk.id}')
    out = ui.console.file.getvalue()
    assert 'CLI ticket' in out and 'running' in out

    from axiomant.ui import SlashCompleter
    assert {'/tickets', '/ticket'}.issubset(SlashCompleter.COMMANDS)


def test_queue_worker_claims_and_releases_exclusive_model(tmp_path):
    """The worker starts a real agent turn and releases the model lock."""
    from starlette.testclient import TestClient

    from axiomant.web import Workspace, create_app

    calls = []

    class AgentModel:
        def stream_chat(self, messages, tools):
            calls.append(messages[-1]['content'])
            yield 'content', 'work done'
            yield 'done', 'stop'

    token = 'w' * 48
    auth = {'Authorization': 'Bearer ' + token}
    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, AgentModel())
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('auto', str(proj_dir))
        t = ws.store.db.create_ticket('auto', 'Auto process me', 'do the work')
        ws.store.db.update_ticket_status(t.id, 'auto', 'ready')
        # Exclusive model matching the chat's default: only one ticket at a time.
        from axiomant.catalog import ModelSpec
        spec = ModelSpec(id='e2e', enabled=True, exclusive=True)
        ws.ticket_queue.cfg.catalog.append(spec)
        if not any(m.id == 'e2e' for m in ws.cfg.catalog):
            ws.cfg.catalog.append(spec)

        ws.ticket_queue.start(allow_outside_window=True)
        claimed = ws.queue_worker_tick()
        assert len(claimed) == 1 and claimed[0]['id'] == t.id
        assert ws.store.db.get_ticket(t.id, 'auto').status == 'running'
        assert ws.ticket_queue.active_model_uses  # exclusive lock held

        # The dispatcher (not the tick's best-effort restore) owns claim
        # cleanup: the in-flight claim keeps its status until the turn ends.
        t2 = ws.store.db.create_ticket('auto', 'Second', 'later')
        ws.store.db.update_ticket_status(t2.id, 'auto', 'ready')
        assert ws.ticket_queue.dispatch_one('auto') is None  # model busy: no second claim

        # Wait for the agent turn to finish; it must release the lock.
        # The wait is bounded but generous: on loaded CI runners a turn can
        # take a while, and a short wait would make this test flaky.
        deadline = time.monotonic() + 60
        while ws.ticket_claims and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ws.ticket_claims == {}
        assert ws.ticket_queue.active_model_uses == {}
        # The turn actually processed the ticket.
        assert any('Auto process me' in c for c in calls)
    finally:
        ws.close()


def test_queue_next_tool_honours_dispatcher_rules(tmp_path):
    """queue_next claims via the dispatcher when one is injected."""
    from axiomant.catalog import ModelSpec
    from axiomant.config import AppConfig
    from axiomant.context_tools import execute_ticket_tool
    from axiomant.database import Database
    from axiomant.dispatcher import TicketQueueDispatcher

    cfg = AppConfig()
    cfg.llm.model = 'm'
    cfg.catalog = [ModelSpec(id='m', exclusive=True)]
    db = Database(tmp_path)
    dq = TicketQueueDispatcher(db, cfg, work_hours=(9, 17))

    t = db.create_ticket('p', 'only one', '')
    db.update_ticket_status(t.id, 'p', 'ready')

    # Stopped dispatcher: no claim through the tool.
    text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db, dispatcher=dq)
    assert ok and text == 'No ready tickets'

    dq.start(allow_outside_window=True)
    text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db, dispatcher=dq)
    assert ok and t.id in text
    assert dq.active_model_uses  # exclusive lock registered

    # Exclusive model blocks a second claim through the same tool.
    t2 = db.create_ticket('p', 'second', '')
    db.update_ticket_status(t2.id, 'p', 'ready')
    text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db, dispatcher=dq)
    assert ok and text == 'No ready tickets'
    dq.release(t, 'm')
    text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db, dispatcher=dq)
    assert ok and t2.id in text


def test_queue_stop_after_current_pauses_worker(tmp_path):
    """Stop without cancel pauses after the current turn releases."""
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, QuietModel())
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('stop', str(proj_dir))
        t = ws.store.db.create_ticket('stop', 'Last one', 'finish me')
        ws.store.db.update_ticket_status(t.id, 'stop', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        claimed = ws.queue_worker_tick()
        assert len(claimed) == 1

        ws.ticket_queue.stop(cancel_current=False)
        deadline = time.monotonic() + 60
        while ws.ticket_claims and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ws.ticket_claims == {}
        # After the release the queue is paused, so no further claims happen.
        assert ws.ticket_queue.is_running() is False
        assert ws.queue_worker_tick() == []
    finally:
        ws.close()


def test_queue_window_midnight_boundaries():
    """start==end means never; window boundaries are exact."""
    with tempfile.TemporaryDirectory() as td:
        dq, _ = make_dispatcher(td, work_hours=(0, 0))   # empty window
        assert all(dq.is_queue_window(_at_hour(h)) is False for h in range(24))
        full, _ = make_dispatcher(td, work_hours=(0, 23))  # nearly full day
        assert full.is_queue_window(_at_hour(23)) is False  # end exclusive
        wrap, _ = make_dispatcher(td, work_hours=(17, 9))   # default night window
        for h in (17, 18, 23, 0, 5, 8):
            assert wrap.is_queue_window(_at_hour(h)) is True
        for h in (9, 12, 16):
            assert wrap.is_queue_window(_at_hour(h)) is False


def test_concurrent_claims_never_take_the_same_ticket():
    """Many threads claiming from one DB claim disjoint tickets."""
    import threading
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td))
        ids = []
        for i in range(12):
            t = db.create_ticket('p', f't{i}', 'd')
            db.update_ticket_status(t.id, 'p', 'ready')
            ids.append(t.id)
        claimed = []
        barrier = threading.Barrier(6)

        def worker():
            barrier.wait()
            for _ in range(2):
                t = db.claim_next_ticket('p')
                if t is not None:
                    with lock:
                        claimed.append(t.id)

        lock = threading.Lock()
        threads = [threading.Thread(target=worker) for _ in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert sorted(claimed) == sorted(ids)  # every ticket exactly once


def test_running_claim_cannot_be_finished_without_turn_completion(tmp_path):
    """Tool status changes cannot release a claim out from under its turn."""
    from axiomant.catalog import ModelSpec
    from axiomant.config import AppConfig
    from axiomant.context_tools import execute_ticket_tool
    from axiomant.database import Database
    from axiomant.dispatcher import TicketQueueDispatcher

    cfg = AppConfig()
    cfg.llm.model = 'm'
    cfg.catalog = [ModelSpec(id='m', exclusive=True)]
    db = Database(Path(tmp_path))
    dq = TicketQueueDispatcher(db, cfg, work_hours=(9, 17))
    dq.start(allow_outside_window=True)
    ticket = db.create_ticket('p', 't', '')
    db.update_ticket_status(ticket.id, 'p', 'ready')
    text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db, dispatcher=dq)
    assert ok and dq.active_model_uses

    text, ok = execute_ticket_tool('finish_ticket', {'id': ticket.id, 'project': 'p'}, db, dispatcher=dq)
    assert not ok and 'stop the running ticket turn' in text
    assert db.get_ticket(ticket.id, 'p').status == 'running'
    assert dq.active_model_uses

    # Once the actual turn has completed, its normal finalizer releases the
    # claim and the ticket can be reviewed.
    dq.release(ticket, dq.cfg.llm.model)
    db.update_ticket_status(ticket.id, 'p', 'review', expected_status='running')
    text, ok = execute_ticket_tool('finish_ticket', {'id': ticket.id, 'project': 'p'}, db, dispatcher=dq)
    # review is idempotent for the tool's explicit finish operation only when
    # the row is still running; a second finish is rejected by the state machine.
    assert not ok


def test_web_update_status_leaves_no_stale_claim(tmp_path):
    """The web path moving a ticket out of running clears dispatcher state too."""
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, QuietModel())
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('rel', str(proj_dir))
        t = ws.store.db.create_ticket('rel', 'x', 'y')
        ws.store.db.update_ticket_status(t.id, 'rel', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        claimed = ws.queue_worker_tick()
        assert len(claimed) == 1
        # Move the ticket out of running through the same DB call the web
        # action uses; the agent turn end releases the claim on its own.
        t_now = ws.store.db.update_ticket_status(t.id, 'rel', 'review')
        assert t_now.status == 'review'
        # Waiting for the turn also proves close()/release leave no stale state.
        deadline = time.monotonic() + 60
        while ws.ticket_claims and time.monotonic() < deadline:
            time.sleep(0.05)
        assert ws.ticket_claims == {}
    finally:
        ws.close()


def test_queue_config_set_is_atomic_and_persists(tmp_path):
    """queue_config_set swaps config and dispatcher window as one unit."""
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, QuietModel())
    try:
        result = ws.queue_config_set({'enabled': True, 'start_hour': 21,
                                      'end_hour': 6, 'poll_interval': 45})
        assert result['enabled'] is True and result['start_hour'] == 21
        assert result['end_hour'] == 6 and result['poll_interval'] == 45.0
        # Dispatcher live state follows the new window.
        assert (ws.ticket_queue.work_start, ws.ticket_queue.work_end) == (21, 6)
        assert ws.ticket_queue.poll_interval == 45.0
        # The change is persisted to config.toml.
        try:
            import tomllib
        except ModuleNotFoundError:  # Python 3.10
            import tomli as tomllib
        saved = tomllib.loads(cfg.config_path.read_text())
        assert saved['queue']['enabled'] is True and saved['queue']['start_hour'] == 21
        assert saved['queue']['end_hour'] == 6 and saved['queue']['poll_interval'] == 45.0
        # Omitted keys keep their values; invalid hours are rejected.
        partial = ws.queue_config_set({})
        assert partial['start_hour'] == 21 and partial['end_hour'] == 6
        with pytest.raises(ValueError):
            ws.queue_config_set({'start_hour': 24})
    finally:
        ws.close()


def test_default_window_runs_outside_work_hours():
    """The default queue window covers 17:00-09:00, i.e. outside work hours."""
    from axiomant.config import QueueConfig
    q = QueueConfig()
    assert (q.start_hour, q.end_hour) == (17, 9)
    dq = TicketQueueDispatcher(None, None, work_hours=(q.start_hour, q.end_hour))
    inside_works = (10, 12, 16)
    night = (17, 20, 23, 0, 4, 8)
    for h in inside_works:
        assert dq.is_queue_window(_at_hour(h)) is False
    for h in night:
        assert dq.is_queue_window(_at_hour(h)) is True


def test_stale_running_ticket_is_reclaimed(tmp_path):
    """A crashed claim (running, untouched beyond the timeout) returns to ready."""
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    cfg.queue.claim_timeout = 0.05
    ws = Workspace(cfg, QuietModel())
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('rec', str(proj_dir))
        t = ws.store.db.create_ticket('rec', 'stuck', 'd')
        # Simulate a crash: claim directly in the DB, no local claim map.
        ws.store.db.update_ticket_status(t.id, 'rec', 'ready')
        ws.store.db.update_ticket_status(t.id, 'rec', 'running')
        time.sleep(0.12)
        recovered = ws.reclaim_stale_tickets()
        assert [x.id for x in recovered] == [t.id]
        assert ws.store.db.get_ticket(t.id, 'rec').status == 'ready'
        # A fresh claim is never reclaimed.
        ws.store.db.update_ticket_status(t.id, 'rec', 'running')
        assert ws.reclaim_stale_tickets() == []
        assert ws.store.db.get_ticket(t.id, 'rec').status == 'running'
    finally:
        ws.close()


def test_database_reclaim_honors_protected_ids(tmp_path):
    """protected_ids keep live rows even when their timestamps look stale."""
    db = Database(tmp_path)
    for name in ('a', 'b'):
        t = db.create_ticket('p', name, '')
        db.update_ticket_status(t.id, 'p', 'ready')
        claimed = db.claim_next_ticket('p')
        assert claimed is not None and claimed.status == 'running'
    with db.transaction() as conn:
        conn.execute("UPDATE tickets SET updated_at=? WHERE status='running'",
                     ('2000-01-01T00:00:00+00:00',))
    rows = db.read("SELECT id FROM tickets WHERE project='p' AND status='running'")
    running = {row['id'] for row in rows}
    assert len(running) == 2
    # Protect exactly one of the two aged claims.
    protected = next(iter(running))
    other = (running - {protected}).pop()
    recovered = db.reclaim_stale_tickets(1, (protected,))
    assert [t.id for t in recovered] == [other]
    assert db.get_ticket(protected, 'p').status == 'running'  # untouched


def test_workspace_reclaim_never_touches_registered_claims(tmp_path):
    """A running claim registered in the dispatcher survives a stale row."""
    from axiomant.web import Workspace

    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, None)
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('hb', str(proj_dir))
        t = ws.store.db.create_ticket('hb', 'slow', 'd')
        ws.store.db.update_ticket_status(t.id, 'hb', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        claimed = ws.ticket_queue.dispatch_one('hb')
        assert claimed is not None and claimed.id == t.id
        # Age the row beyond any timeout, then lower the timeout itself.
        with ws.store.db.transaction() as conn:
            conn.execute("UPDATE tickets SET updated_at=? WHERE id=?",
                         ('2000-01-01T00:00:00+00:00', t.id))
        ws.cfg.queue.claim_timeout = 0.2
        assert ws.reclaim_stale_tickets() == []
        assert ws.store.db.get_ticket(t.id, 'hb').status == 'running'
        # Once the claim registration is gone, the same old row is reclaimed.
        ws.ticket_queue.forget_claims([t.id])
        assert [x.id for x in ws.reclaim_stale_tickets()] == [t.id]
    finally:
        ws.close()


def test_live_claim_heartbeat_survives_reclaim(tmp_path):
    """A registered long-running claim is kept fresh, never reclaimed.

    The QuietModel turn finishes quickly and legitimately releases the
    claim, so the assertion is on the DB status *while the claim map is
    still populated*: the heartbeat must prevent reclaim during the turn.
    """
    from axiomant.web import Workspace

    class SlowModel:
        def stream_chat(self, messages, tools):
            import time as _t
            _t.sleep(0.6)  # longer than the claim timeout
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    cfg.queue.claim_timeout = 0.2
    ws = Workspace(cfg, SlowModel())
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('hb', str(proj_dir))
        t = ws.store.db.create_ticket('hb', 'long turn', 'd')
        ws.store.db.update_ticket_status(t.id, 'hb', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        started = ws.queue_worker_tick()
        assert started and started[0]['id'] == t.id
        # Mid-turn: the claim stays registered and the row is never sent back
        # to 'ready'. The turn's normal finish ('review') can race the poll
        # window (release updates the row before it pops the in-memory claim),
        # so that state is legitimate; any reclaim would not be.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and ws.ticket_claims:
            status = ws.store.db.get_ticket(t.id, 'hb').status
            assert status != 'ready', \
                f'live claim was reclaimed mid-turn: {status}'
            time.sleep(0.05)
        # After the turn finished the claim was released normally.
        assert not ws.ticket_claims
    finally:
        ws.close()


def test_web_status_change_outside_running_does_not_block(tmp_path):
    """A ticket API call answers while the workspace lock is held by a tick.

    The queue actions that share state with the worker (start/stop/config)
    deliberately take the workspace lock; plain ticket reads never do, so
    they must stay responsive even while the worker holds it.
    """
    import threading
    from starlette.testclient import TestClient
    from axiomant.web import Workspace, create_app

    token = 'e' * 48
    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, None)
    try:
        proj_dir = tmp_path / 'proj'
        proj_dir.mkdir()
        ws.store.db.add_project('resp', str(proj_dir))
        t = ws.store.db.create_ticket('resp', 't', 'd')
        ws.store.db.update_ticket_status(t.id, 'resp', 'ready')
        # Hold the workspace lock like a long tick would. The TestClient is
        # opened BEFORE the lock is taken: its lifespan shutdown would
        # otherwise wait for the worker that the lock also guards.
        app = create_app(ws, token)
        with TestClient(app, headers={'Authorization': 'Bearer ' + token}) as client:
            ws.lock.acquire()
            try:
                result = {}
                def call():
                    result['r'] = client.post('/api', json={
                        'id': '', 'op': 'ticket', 'action': 'list', 'project': 'resp'})
                thread = threading.Thread(target=call)
                thread.start()
                thread.join(8)
                assert not thread.is_alive(), 'ticket list blocked behind the workspace lock'
                assert result['r'].status_code == 200
                # Control: a queue action DOES take the lock and waits.
                blocked = threading.Event()
                def queue_call():
                    blocked.set()
                    client.post('/api', json={'id': '', 'op': 'ticket',
                                              'action': 'queue_stop', 'cancel_current': True})
                qthread = threading.Thread(target=queue_call)
                qthread.start()
                blocked.wait(2)
                qthread.join(0.5)
                assert qthread.is_alive(), 'queue_stop should wait for the workspace lock'
            finally:
                ws.lock.release()
                qthread.join(5)
    finally:
        ws.close()


def test_ui_assets_reference_tickets():
    """The web UI ships the tickets panel (button, handler, commands)."""
    import re
    static = Path(__file__).resolve().parents[1] / 'axiomant' / 'static'
    html = (static / 'index.html').read_text(encoding='utf-8')
    js = (static / 'app.js').read_text(encoding='utf-8')
    assert 'id="tickets"' in html
    assert "$('tickets').onclick = () => ticketsPanel();" in js
    assert "action:'queue_start'" in js and "action:'create'" in js
    assert "'/tickets':'tickets'" in js
    css = (static / 'style.css').read_text(encoding='utf-8')
    assert '.ticket' in css and '.badge.running' in css


def test_queue_setting_via_generic_settings_ui(tmp_path):
    """queue.* keys are editable through the generic settings operation."""
    from axiomant.web_controls import EDITABLE, manage
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, QuietModel())
    try:
        assert 'queue.poll_interval' in EDITABLE and 'queue.enabled' in EDITABLE
        manage(ws, {'op': 'setting', 'id': 'queue.poll_interval', 'value': '12'})
        assert ws.cfg.queue.poll_interval == 12.0
        assert ws.ticket_queue.poll_interval == 12.0
        manage(ws, {'op': 'setting', 'id': 'queue.start_hour', 'value': '5'})
        assert ws.ticket_queue.work_start == 5
    finally:
        ws.close()


def test_unknown_model_hint_does_not_bypass_exclusive_lock(tmp_path):
    from axiomant.catalog import ModelSpec
    cfg = AppConfig()
    cfg.llm.model = 'default-exclusive'
    cfg.catalog = [ModelSpec(id='default-exclusive', exclusive=True)]
    db = Database(tmp_path)
    dq = TicketQueueDispatcher(db, cfg)
    dq.start(allow_outside_window=True)
    tickets = [db.create_ticket('p', f't{i}', '', model_hint='missing') for i in range(2)]
    for ticket in tickets:
        db.update_ticket_status(ticket.id, 'p', 'ready')
    assert dq.dispatch_one('p') is None
    assert all(db.get_ticket(t.id, 'p').status == 'ready' for t in tickets)
    assert dq.active_model_uses == {}


def test_reclaim_releases_only_recovered_claim(tmp_path):
    from axiomant.catalog import ModelSpec
    cfg = AppConfig()
    cfg.llm.model = 'exclusive-a'
    cfg.catalog = [ModelSpec(id='exclusive-a', exclusive=True),
                   ModelSpec(id='exclusive-b', exclusive=True)]
    db = Database(tmp_path)
    dq = TicketQueueDispatcher(db, cfg)
    dq.start(allow_outside_window=True)
    live = db.create_ticket('a', 'live', '', model_hint='exclusive-a')
    stale = db.create_ticket('b', 'stale', '', model_hint='exclusive-b')
    for ticket in (live, stale):
        db.update_ticket_status(ticket.id, ticket.project, 'ready')
    claimed_live = dq.dispatch_one('a')
    claimed_stale = dq.dispatch_one('b')
    assert claimed_stale is not None
    with db.transaction() as conn:
        conn.execute('UPDATE tickets SET updated_at=? WHERE id=?',
                     ('2000-01-01T00:00:00+00:00', stale.id))
    recovered = db.reclaim_stale_tickets(1)
    assert [t.id for t in recovered] == [stale.id]
    dq.forget_claims([t.id for t in recovered])
    assert dq.claims[claimed_live.id] is claimed_live
    assert dq.active_model_uses == {'exclusive-a': claimed_live.id}


def test_successful_queue_turn_moves_ticket_to_review(tmp_path):
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    cfg.queue.claim_timeout = 0
    ws = Workspace(cfg, QuietModel())
    try:
        (tmp_path / 'proj').mkdir()
        ws.store.db.add_project('p', str(tmp_path / 'proj'))
        ticket = ws.store.db.create_ticket('p', 'work', 'do it')
        ws.store.db.update_ticket_status(ticket.id, 'p', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        started = ws.queue_worker_tick()
        assert len(started) == 1
        ws.wait(started[0]['chat'], 5)
        deadline = time.monotonic() + 5
        while ws.ticket_claims and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ws.store.db.get_ticket(ticket.id, 'p').status == 'review'
        assert ws.ticket_claims == {}
        assert ws.ticket_queue.claims == {}
    finally:
        ws.close()


def test_fast_queue_turn_cannot_leave_orphan_claim(tmp_path, monkeypatch):
    """A finalizer may run before launch() returns; registration must still win."""
    import threading
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    cfg.queue.claim_timeout = 0
    ws = Workspace(cfg, QuietModel())
    finalized = threading.Event()
    original_release = ws.release_ticket_claim

    def release_and_signal(*args, **kwargs):
        result = original_release(*args, **kwargs)
        finalized.set()
        return result

    monkeypatch.setattr(ws, 'release_ticket_claim', release_and_signal)
    original_launch = ws.launch

    def launch_and_wait_for_finalizer(*args, **kwargs):
        result = original_launch(*args, **kwargs)
        assert finalized.wait(5), 'agent finalizer did not run'
        return result

    monkeypatch.setattr(ws, 'launch', launch_and_wait_for_finalizer)
    try:
        (tmp_path / 'proj').mkdir()
        ws.store.db.add_project('p', str(tmp_path / 'proj'))
        ticket = ws.store.db.create_ticket('p', 'fast', 'done')
        ws.store.db.update_ticket_status(ticket.id, 'p', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        started = ws.queue_worker_tick()
        assert len(started) == 1
        ws.wait(started[0]['chat'], 5)
        assert ws.ticket_claims == {}
        assert ws.ticket_queue.claims == {}
        assert ws.store.db.get_ticket(ticket.id, 'p').status == 'review'
    finally:
        ws.close()


def test_queue_stop_cancels_turn_before_releasing_model(tmp_path):
    import threading
    from axiomant.catalog import ModelSpec
    from axiomant.web import Workspace

    class BlockingModel:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()

        def stream_chat(self, messages, tools):
            self.started.set()
            while not self.release.is_set():
                self.release.wait(0.01)
                # Let cancellation be observed between stream chunks.
                from axiomant import cancellation
                cancellation.check()
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    cfg.llm.model = 'e2e'
    cfg.catalog = [ModelSpec(id='e2e', exclusive=True)]
    model = BlockingModel()
    ws = Workspace(cfg, model)
    try:
        (tmp_path / 'proj').mkdir()
        ws.store.db.add_project('p', str(tmp_path / 'proj'))
        first = ws.store.db.create_ticket('p', 'first', 'work')
        ws.store.db.update_ticket_status(first.id, 'p', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        started = ws.queue_worker_tick()
        assert len(started) == 1 and model.started.wait(2)

        result = {}
        errors = []
        def stop_queue():
            try:
                result.update(status=ws.queue_control('stop', cancel_current=True))
            except Exception as exc:
                errors.append(exc)

        stopper = threading.Thread(target=stop_queue)
        stopper.start()
        stopper.join(2)
        assert not stopper.is_alive(), 'stop deadlocked while joining the agent'
        assert not errors
        assert result['status']['running'] is False
        assert ws.ticket_claims == {}
        assert ws.ticket_queue.claims == {}
        assert ws.ticket_queue.active_model_uses == {}
        assert ws.store.db.get_ticket(first.id, 'p').status == 'ready'
    finally:
        model.release.set()
        ws.close()


def test_background_worker_close_cannot_join_unstarted_thread(tmp_path, monkeypatch):
    import threading
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    ws = Workspace(cfg, QuietModel())
    original_start = threading.Thread.start
    at_window = threading.Event()
    release = threading.Event()

    def delayed_start(thread):
        if getattr(thread._target, '__name__', '') == 'safe_title':
            at_window.set()
            release.wait(5)
        return original_start(thread)

    monkeypatch.setattr(threading.Thread, 'start', delayed_start)
    starter = threading.Thread(target=ws.start_title_turn, args=('missing-chat',))
    closer = None
    try:
        starter.start()
        assert at_window.wait(2)
        errors = []
        def close():
            try:
                ws.close()
            except Exception as exc:
                errors.append(exc)
        closer = threading.Thread(target=close)
        closer.start()
        closer.join(1)
        assert closer.is_alive(), 'close should wait for the lock held by starter'
        release.set()
        starter.join(2)
        closer.join(5)
        assert not errors
    finally:
        release.set()
        starter.join(5)
        if closer is not None:
            closer.join(5)
        ws.close()


def test_manual_status_change_is_rejected_while_turn_is_running(tmp_path):
    import threading
    from axiomant.catalog import ModelSpec
    from axiomant.web import Workspace
    from axiomant.web_controls import ticket_actions

    class BlockingModel:
        def __init__(self):
            self.started = threading.Event()
            self.release = threading.Event()

        def stream_chat(self, messages, tools):
            self.started.set()
            self.release.wait(5)
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    cfg.llm.model = 'e2e'
    cfg.catalog = [ModelSpec(id='e2e', exclusive=True)]
    model = BlockingModel()
    ws = Workspace(cfg, model)
    try:
        (tmp_path / 'proj').mkdir()
        ws.store.db.add_project('p', str(tmp_path / 'proj'))
        ticket = ws.store.db.create_ticket('p', 'manual', 'work')
        ws.store.db.update_ticket_status(ticket.id, 'p', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        assert len(ws.queue_worker_tick()) == 1 and model.started.wait(2)
        with pytest.raises(ValueError, match='running ticket'):
            ticket_actions(ws, {'action': 'update_status', 'project': 'p',
                                'tid': ticket.id, 'status': 'review'})
        assert ws.store.db.get_ticket(ticket.id, 'p').status == 'running'
        assert ws.ticket_claims
    finally:
        model.release.set()
        ws.close()


def test_ticket_tools_do_not_depend_on_memory_setting(tmp_path):
    from axiomant.agent import Agent
    from axiomant.config import AppConfig
    from axiomant.database import Database

    cfg = AppConfig(chat_dir=tmp_path, memory_enabled=False)
    db = Database(tmp_path)
    agent = Agent(cfg, type('Store', (), {'db': db})(), None)
    names = {tool['function']['name'] for tool in agent.tools(include_hidden=True)}
    assert {'create_ticket', 'queue_next', 'finish_ticket'} <= names


def test_claim_map_and_model_lock_are_released_together(tmp_path, monkeypatch):
    """Observers cannot see an empty chat map with a retained model lock."""
    import threading
    from axiomant.catalog import ModelSpec
    from axiomant.web import Workspace

    class QuietModel:
        def stream_chat(self, messages, tools):
            yield 'content', 'done'
            yield 'done', 'stop'

    cfg = _e2e_cfg(tmp_path)
    cfg.llm.model = 'e2e'
    cfg.catalog = [ModelSpec(id='e2e', exclusive=True)]
    cfg.queue.claim_timeout = 0
    ws = Workspace(cfg, QuietModel())
    original_release = ws.ticket_queue.release
    release_started = threading.Event()
    finish_release = threading.Event()

    def controlled_release(ticket, model_id=''):
        release_started.set()
        assert finish_release.wait(5)
        return original_release(ticket, model_id)

    monkeypatch.setattr(ws.ticket_queue, 'release', controlled_release)
    try:
        (tmp_path / 'proj').mkdir()
        ws.store.db.add_project('p', str(tmp_path / 'proj'))
        ticket = ws.store.db.create_ticket('p', 'atomic', 'work')
        ws.store.db.update_ticket_status(ticket.id, 'p', 'ready')
        ws.ticket_queue.start(allow_outside_window=True)
        started = ws.queue_worker_tick()
        assert len(started) == 1
        assert release_started.wait(5)
        # While model release is in progress, the chat claim must remain visible.
        assert ws.ticket_claims
        finish_release.set()
        ws.wait(started[0]['chat'], 5)
        deadline = time.monotonic() + 5
        while (ws.ticket_claims or ws.ticket_queue.active_model_uses) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ws.ticket_claims == {}
        assert ws.ticket_queue.active_model_uses == {}
    finally:
        finish_release.set()
        ws.close()
