"""Fixtures over disposable native collections, shared by every test module."""
from types import SimpleNamespace

import pytest
try:
    from anki.collection import Collection
except ImportError:  # Anki before 2.1.28 opens collections through anki.storage.
    from anki.storage import Collection
from plugin import AnkiConnect, compat
from plugin.services import Services


@pytest.fixture
def native(tmp_path):
    import inspect
    import anki.lang
    # Before 2.1.22 it was named setLang.
    set_lang = getattr(anki.lang, 'set_lang', None) or anki.lang.setLang
    # Anki 2.1.44 and earlier also require a locale folder.
    set_lang('en', *([''] if 'locale_dir' in inspect.signature(set_lang).parameters else []))
    col = Collection(str(tmp_path / 'collection.anki2'))
    if hasattr(col, 'set_v3_scheduler') and not col.v3_scheduler():
        # 2.1.45-2.1.65 create v2 collections; the scheduling API requires v3.
        col.set_v3_scheduler(True)
    owner = AnkiConnect()
    runtime = owner.runtime
    runtime._collection, runtime._session, runtime.profile_name = col, 'test-session', 'test'
    runtime.active_reviewer_card = None
    service = Services(runtime, col, 'test-session')
    try:
        yield owner, service
    finally:
        col.close()


@pytest.fixture
def admitted(native, monkeypatch):
    import aqt
    import concurrent.futures
    from plugin import util
    owner, service = native
    work_queue, timers, notifications = [], [], []
    mw = SimpleNamespace(col=service.col, pm=SimpleNamespace(name='test'), reviewer=None, state='deckBrowser',
                         _background_op_count=0, addonManager=SimpleNamespace(getConfig=lambda module: util.DEFAULT_CONFIG))
    def increase(): mw._background_op_count += 1
    def decrease(): mw._background_op_count -= 1
    mw._increase_background_ops, mw._decrease_background_ops = increase, decrease
    def background(task, on_done, **kwargs):
        def run():
            future = concurrent.futures.Future()
            try: future.set_result(task())
            except Exception as error: future.set_exception(error)
            on_done(future)
        work_queue.append(run)
    mw.taskman = SimpleNamespace(run_in_background=background, run_on_main=work_queue.append)
    mw.reset = lambda: notifications.append('reset')
    monkeypatch.setattr(aqt, 'mw', mw)
    # Releases before 2.1.66 have no on_op_finished; compat uses the patched one when present.
    finished = lambda mw, change, initiator=None: notifications.append(change)
    try:
        import aqt.operations
        monkeypatch.setattr(aqt.operations, 'on_op_finished', finished, raising=False)
    except ImportError:
        # Anki 2.1.44 and earlier have no operations module.
        monkeypatch.setattr(compat, 'on_op_finished', finished)
    owner.runtime.schedule = timers.append
    owner.runtime.schedule_later = timers.append
    owner.runtime.operations.schedule = timers.append
    owner.runtime.current_session()
    def drain():
        while timers or work_queue:
            (work_queue if work_queue else timers).pop(0)()
    return owner, service, drain, work_queue, notifications
