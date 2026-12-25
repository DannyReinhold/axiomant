
import pytest
from axiomant.database import Database
from axiomant.dispatcher import TicketQueueDispatcher
from axiomant.config import AppConfig, QueueConfig
from pathlib import Path
import tempfile

def test_ticket_lifecycle():
    with tempfile.TemporaryDirectory() as td:
        db=Database(Path(td))
        t=db.create_ticket('proj','Test','desc')
        assert t.status=='draft'
        db.update_ticket_status(t.id,'proj','ready')
        t2=db.get_ticket(t.id,'proj')
        assert t2.status=='ready'
        with pytest.raises(ValueError):
            db.update_ticket_status(t.id,'proj','done')

def test_queue_exclusive():
    cfg=AppConfig()
    cfg.queue=QueueConfig()
    # mock catalog
    from axiomant.catalog import ModelSpec
    cfg.catalog=[ModelSpec(id='m1',exclusive=True)]
    cfg.llm.model='m1'
    with tempfile.TemporaryDirectory() as td:
        db=Database(Path(td))
        dq=TicketQueueDispatcher(db,cfg)
        t=db.create_ticket('p','t','d')
        db.update_ticket_status(t.id,'p','ready')
        claimed=dq.dispatch_one('p')
        assert claimed.id==t.id
        # second claim blocked
        t2=db.create_ticket('p','t2','d')
        db.update_ticket_status(t2.id,'p','ready')
        claimed2=dq.dispatch_one('p')
        assert claimed2 is None

def test_queue_start_stop():
    from axiomant.dispatcher import TicketQueueDispatcher
    from axiomant.config import AppConfig
    from axiomant.database import Database
    from pathlib import Path
    import tempfile
    cfg=AppConfig()
    with tempfile.TemporaryDirectory() as td:
        db=Database(Path(td))
        dq=TicketQueueDispatcher(db,cfg)
        assert dq.is_running()==False
        dq.start()
        assert dq.is_running()==True
        dq.stop(cancel_current=True)
        assert dq.is_running()==False

