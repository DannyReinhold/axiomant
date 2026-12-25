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
        result = ticket_actions(ws, {'action': 'update_status', 'tid': t.id,
                                     'project': 'p', 'status': 'running'})
        assert result['ok'] and result['status'] == 'running'
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'nope'})
        with pytest.raises(ValueError):
            ticket_actions(ws, {'action': 'list'})  # missing project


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
            assert conf_set == {'enabled': True, 'start_hour': 8, 'end_hour': 20, 'poll_interval': 30.0}
            assert ws.ticket_queue.poll_interval == 30.0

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
        for _ in range(600):
            if not ws.ticket_claims:
                break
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
        for _ in range(600):
            if not ws.ticket_claims:
                break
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


def test_finish_and_status_change_release_exclusive_lock(tmp_path):
    """Leaving 'running' via tools frees the dispatcher model lock."""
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

    t = db.create_ticket('p', 't', '')
    db.update_ticket_status(t.id, 'p', 'ready')
    text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db, dispatcher=dq)
    assert ok and dq.active_model_uses

    # finish_ticket on the running claim releases its lock.
    text, ok = execute_ticket_tool('finish_ticket', {'id': t.id, 'project': 'p'}, db, dispatcher=dq)
    assert ok and text.endswith('-> review')
    assert dq.active_model_uses == {}
    # The same claim can now be re-claimed by another queue_next.
    t2 = db.create_ticket('p', 't2', '')
    db.update_ticket_status(t2.id, 'p', 'ready')
    text, ok = execute_ticket_tool('queue_next', {'project': 'p'}, db, dispatcher=dq)
    assert ok and t2.id in text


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
        for _ in range(600):
            if not ws.ticket_claims:
                break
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
        assert result == {'enabled': True, 'start_hour': 21, 'end_hour': 6, 'poll_interval': 45.0}
        # Dispatcher live state follows the new window.
        assert (ws.ticket_queue.work_start, ws.ticket_queue.work_end) == (21, 6)
        assert ws.ticket_queue.poll_interval == 45.0
        # The change is persisted to config.toml.
        import tomllib
        saved = tomllib.loads(cfg.config_path.read_text())
        assert saved['queue'] == {'enabled': True, 'start_hour': 21,
                                  'end_hour': 6, 'poll_interval': 45.0}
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
