from pathlib import Path
from types import SimpleNamespace
import pytest
from plugin import AnkiConnect, compat
from plugin.contract import SCHEMA
from plugin.protocol import Dispatcher, ApiError, Deferred, Operations, completed
from plugin.services import Services, structure_name_key
from plugin.legacy import Legacy
from tests_api.helpers import call


def test_native_collection_round_trip(native):
    owner, service = native
    deck = call(service, 'decks.create', name='Test')
    types = call(service, 'noteTypes.list')
    basic = next(value for value in types if value['name'] == 'Basic')
    note = {'noteType': {'id': basic['id']}, 'deck': {'id': deck['id']}, 'fields': {'Front': 'one', 'Back': 'two'}}
    assert call(service, 'notes.validate', note=note)['valid']
    created = call(service, 'notes.create', **note)
    id = created['noteId']
    assert call(service, 'notes.get', id=id)['fields']['Front'] == 'one'
    call(service, 'notes.update', id=id, patch={'fields': {'Back': 'three'}})
    card_id = call(service, 'notes.get', id=id)['cardIds'][0]
    call(service, 'cards.get', id=card_id)
    call(service, 'cards.render', id=card_id)
    call(service, 'cards.setFlags', ids=[card_id], flag=3)
    prediction = call(service, 'scheduling.predict', cardId=card_id)
    call(service, 'scheduling.answer', cardId=card_id, stateToken=prediction['stateToken'], rating='good')
    call(service, 'reviews.list', cardIds=[card_id])
    call(service, 'statistics.getToday')
    call(service, 'statistics.getReviewDays')
    call(service, 'statistics.getSummary', deck={'id': deck['id']})


def test_completed_writes_are_committed_to_disk(native, monkeypatch, tmp_path):
    import shutil
    import sqlite3
    import aqt
    owner, service = native
    col = service.col
    # AnkiQt.autosave saves through the collection; releases from 23.10.1 save automatically.
    mw = SimpleNamespace(col=col, reset=lambda: None, update_undo_actions=lambda: None,
                         autosave=getattr(col, 'autosave', lambda: None))
    monkeypatch.setattr(aqt, 'mw', mw)
    note = call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'},
                fields={'Front': 'durable'})
    if hasattr(col, '_lastSave'):
        # Before 2.1.45 autosave commits only when 5 minutes have passed since the last save.
        col._lastSave -= 301
    owner.runtime.finish_changes(service)
    # The collection holds an exclusive lock, so read a copy of its files, as a backup would.
    copy = tmp_path / 'copy'
    copy.mkdir()
    for path in Path(col.path).parent.glob(Path(col.path).name + '*'):
        if not path.name.endswith('-shm'):
            shutil.copy(path, copy / path.name)
    db = sqlite3.connect(str(copy / Path(col.path).name))
    try:
        assert db.execute('select count() from notes where id = ?', (int(note['noteId']),)).fetchone() == (1,)
    finally:
        db.close()


def test_scheduler_queue_preserves_native_order_without_consuming_cards(native):
    owner, service = native
    created = [call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'},
                    fields={'Front': str(index)}) for index in range(3)]
    expected = [note['cardIds'][0] for note in created[:2]]

    first = call(service, 'scheduling.getQueue', fetchLimit=2)
    second = call(service, 'scheduling.getQueue', fetchLimit=2)
    default = call(service, 'scheduling.getQueue')

    assert first == second
    assert default['cards'] == first['cards'][:1]
    assert first['cards'] == [{'cardId': id, 'queue': 'new'} for id in expected]
    assert first['newCount'] == 3
    assert first['learningCount'] == first['reviewCount'] == 0
    assert service.col.db.scalar('select count() from revlog') == 0


def test_answer_returns_created_review_with_later_history(native):
    import time
    owner, service = native
    reason = service.runtime.capability_reason('scheduling.answer', service.col)
    if reason:
        pytest.skip(reason)
    note = call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'},
                fields={'Front': 'review identity'})
    card_id = note['cardIds'][0]
    call(service, 'scheduling.setDueDate', cardIds=[card_id], days='0')
    # Imported history and clocks with different precision can put an existing
    # manual entry after the answer's timestamp.
    future_id = int(time.time() * 1000) + 60000
    service.col.db.execute('update revlog set id=? where cid=?', future_id, int(card_id))
    previous = set(service.col.db.list('select id from revlog where cid=?', int(card_id)))
    assert previous == {future_id}
    prediction = call(service, 'scheduling.predict', cardId=card_id)
    result = call(service, 'scheduling.answer', cardId=card_id, stateToken=prediction['stateToken'], rating='easy')
    added = set(service.col.db.list('select id from revlog where cid=?', int(card_id))) - previous
    assert added == {int(result['reviewId'])}
    assert service.col.db.scalar('select ease from revlog where id=?', int(result['reviewId'])) == 4


def test_dispatcher_validation_and_notifications():
    invoked = []
    runtime = SimpleNamespace(invoke=lambda method, params: invoked.append(method) or completed({}))
    dispatcher = Dispatcher(runtime)
    bad = dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': 'notes.get', 'params': {'id': 1}})
    assert bad.value['error']['data']['type'] == 'invalidParams'
    notification = dispatcher.request({'jsonrpc': '2.0', 'method': 'decks.create', 'params': {'name': 'X'}})
    assert notification.value is None
    assert not invoked


def test_bulk_atomic_validation_and_media_ownership(native, tmp_path, monkeypatch):
    owner, service = native
    legacy = Legacy(owner, service)
    legacy.call('createDeck', {'deck': 'Test'})
    service.store_bytes('existing.txt', b'original', 'replace')
    service.store_bytes('unrelated.txt', b'keep')
    source = {'modelName': 'Basic', 'deckName': 'Test', 'fields': {'Front': 'a', 'Back': 'b'},
              'audio': [{'filename': 'existing.txt', 'data': 'aW5jb21pbmc=', 'fields': ['Back']}]}
    def fail_after_media_install(*args):
        assert (Path(service.col.media.dir()) / 'existing.txt').read_bytes() == b'incoming'
        raise RuntimeError('native note write failed')
    with monkeypatch.context() as patch:
        patch.setattr(service.col, 'add_notes' if hasattr(service.col, 'add_notes') else 'add_note', fail_after_media_install)
        with pytest.raises(RuntimeError, match='native note write failed'):
            legacy.add_notes([source], True)
    assert (Path(service.col.media.dir()) / 'existing.txt').read_bytes() == b'original'
    assert (Path(service.col.media.dir()) / 'unrelated.txt').read_bytes() == b'keep'
    assert not service.col.find_notes('')
    note = legacy.created_note(source)
    with pytest.raises(ApiError):
        call(service, 'notes.createMany', notes=[note, note], atomic=True)
    assert not service.col.find_notes('')


def test_structures_presets_tags_and_decks(native):
    owner, service = native
    model = call(service, 'noteTypes.create', name='Test Type', fields=[{'name': 'F'}, {'name': 'B'}],
                 templates=[{'name': 'Card', 'questionHtml': '{{F}}', 'answerHtml': '{{B}}'}])
    call(service, 'noteTypes.get', noteType={'id': model['id']})
    call(service, 'noteTypes.editStructure', noteType={'id': model['id']}, edits=[{'op': 'updateField', 'name': 'F', 'patch': {'name': 'Front'}}])
    call(service, 'noteTypes.getTemplateUsage', noteType={'id': model['id']})
    call(service, 'noteTypes.replaceText', find='{{B}}', replace='{{Front}}', noteTypes=[{'id': model['id']}])
    deck = call(service, 'decks.create', name='Test')
    call(service, 'decks.getCounts', deck={'id': deck['id']})
    preset = call(service, 'deckPresets.create', name='Preset')
    call(service, 'deckPresets.get', preset={'id': preset['id']})
    call(service, 'deckPresets.update', preset={'id': preset['id']}, settings={'newPerDay': 30})
    call(service, 'deckPresets.assign', decks=[{'id': deck['id']}], preset={'id': preset['id']})
    note = call(service, 'notes.create', noteType={'id': model['id']}, deck={'id': deck['id']}, fields={'Front': 'X'})
    call(service, 'tags.add', noteIds=[note['noteId']], tags=['a'])
    call(service, 'tags.replace', noteIds=[note['noteId']], **{'from': 'a', 'to': 'b'})
    call(service, 'tags.remove', noteIds=[note['noteId']], tags=['b'])
    call(service, 'tags.deleteUnused')
    call(service, 'deckPresets.delete', preset={'id': preset['id']}, replacement={'id': '1'})
    call(service, 'notes.delete', ids=[note['noteId']])
    call(service, 'noteTypes.deleteUnused', noteTypes=[{'id': model['id']}])
    call(service, 'decks.delete', decks=[{'id': deck['id']}], deleteCards=True)


def test_historical_reviews_transaction_and_sync_flags(native):
    owner, service = native
    note = call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': 'history'})
    card = note['cardIds'][0]
    before = service.card(card)._to_backend_card().SerializeToString()
    review = {'id': '100', 'cardId': card, 'rating': 'good', 'interval': {'value': 4, 'unit': 'days'},
              'previousInterval': {'value': 1, 'unit': 'days'}, 'factor': {'encoding': 'legacySm2EasePermille', 'value': 2500},
              'elapsedMs': 500, 'kind': 'review'}
    assert call(service, 'advanced.reviews.import', reviews=[review]) == {'changedCount': 1}
    assert service.col.db.scalar('select usn from revlog where id=100') == -1
    assert service.card(card)._to_backend_card().SerializeToString() == before
    with pytest.raises(ApiError):
        call(service, 'advanced.reviews.import', reviews=[{**review, 'id': '101'}, review])
    assert not service.col.db.scalar('select 1 from revlog where id=101')


def test_search_cursor_query_binding_and_deleted_ids(native):
    owner, service = native
    ids = [call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': str(index)})['noteId'] for index in range(3)]
    page = call(service, 'notes.search', query='', limit=1)
    with pytest.raises(ApiError) as error:
        call(service, 'notes.search', query='tag:x', limit=1, cursor=page['nextCursor'])
    assert error.value.kind == 'invalidParams'
    assert page['nextCursor'] in owner.runtime.cursors
    call(service, 'notes.delete', ids=[ids[1]])
    second = call(service, 'notes.search', query='', limit=1, cursor=page['nextCursor'])
    assert second['ids'] == []
    with pytest.raises(ApiError) as error:
        call(service, 'notes.search', query='', limit=1, cursor=page['nextCursor'])
    assert error.value.kind == 'staleCursor'
    final = call(service, 'notes.search', query='', limit=1, cursor=second['nextCursor'])
    assert final == {'ids': [ids[2]], 'nextCursor': None}
    assert not owner.runtime.cursors


@pytest.mark.parametrize('action', ['findCards', 'findNotes'])
def test_legacy_large_search_releases_snapshot(native, action):
    owner, service = native
    model = service.col.models.by_name('Basic')
    notes = []
    for index in range(10001):
        note = service.col.new_note(model)
        note['Front'] = str(index)
        notes.append(compat.AddNoteRequest(note=note, deck_id=1))
    service.add_notes(notes)
    expected = sorted(service.col.find_cards('') if action == 'findCards' else service.col.find_notes(''))
    legacy = Legacy(owner, service)
    for _ in range(2):
        assert legacy.call(action, {'query': ''}) == expected
        assert not owner.runtime.cursors


def test_search_cursor_capacity_preserves_other_snapshots(native):
    owner, service = native
    for index in range(3):
        call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': str(index)})
    pages = [call(service, 'notes.search', query='', limit=1) for _ in range(100)]
    with pytest.raises(ApiError) as error:
        call(service, 'notes.search', query='', limit=1)
    assert error.value.kind == 'busy'
    second = call(service, 'notes.search', query='', limit=1, cursor=pages[0]['nextCursor'])
    assert len(owner.runtime.cursors) == 100
    assert all(page['nextCursor'] in owner.runtime.cursors for page in pages[1:])
    call(service, 'notes.search', query='', limit=1, cursor=second['nextCursor'])
    assert len(owner.runtime.cursors) == 99
    assert call(service, 'notes.search', query='', limit=1)['nextCursor']


def test_legacy_signatures_and_reflection(native, monkeypatch):
    from plugin import util
    owner, service = native
    monkeypatch.setattr(util, 'setting', lambda key: util.DEFAULT_CONFIG[key])
    handle = lambda request: owner.handler_async(request).value
    reflected = handle({'action': 'apiReflect', 'version': 6, 'params': {'scopes': ['actions']}})
    assert len(reflected['result']['actions']) == 122
    assert handle({'action': 'version'}) == 6
    assert handle({'action': 'version', 'version': 6}) == {'result': 6, 'error': None}
    monkeypatch.setitem(util.DEFAULT_CONFIG, 'apiKey', 'secret')
    assert handle({'action': 'version', 'version': 4})['error'] == 'valid api key must be provided'
    assert handle({'action': 'version', 'key': 'secret'}) == 6
    # Declarations bind like the historical methods but never execute directly.
    with pytest.raises(TypeError, match=r"AnkiConnect\.addNote\(\) missing 1 required positional argument: 'note'"):
        owner.addNote()
    with pytest.raises(NotImplementedError):
        owner.version()


def test_http_request_parsing_and_deprecated_cors_setting(monkeypatch):
    from plugin import util
    from plugin.web import WebServer, WebRequest, WebClient
    monkeypatch.setattr(util, 'setting', lambda key: util.DEFAULT_CONFIG[key])
    server = WebServer(None, None)
    before = list(util.DEFAULT_CONFIG['webCorsOriginList'])
    monkeypatch.setitem(util.DEFAULT_CONFIG, 'webCorsOrigin', 'https://old.example')
    req = WebRequest(b'POST', {b'origin': b'https://old.example'}, b'')
    assert server.allow_origin(req) == (True, 'https://old.example')
    assert before == util.DEFAULT_CONFIG['webCorsOriginList']
    client = WebClient(None, None)
    partial = b'POST /api/v1 HTTP/1.1\r\nContent-Length: 5\r\n\r\n{}'
    assert client.parse_request(partial) == (None, 0)
    parsed, _ = client.parse_request(partial + b'   ')
    assert parsed.path == b'/api/v1'
    repeated = b'POST / HTTP/1.1\r\nAccept: */*\r\nAccept: application/json\r\nContent-Length: 2\r\n\r\n{}'
    assert client.parse_request(repeated)[0].headers[b'accept'] == b'application/json'
    for header in (b'Content-Length: 2', b'Origin: https://unknown.example'):
        with pytest.raises(ValueError):
            client.parse_request(b'POST / HTTP/1.1\r\n' + header + b'\r\n' + header + b'\r\n\r\n{}')
    # Framing the server cannot honor fails instead of being guessed.
    for head in (b'POST / HTTP/2.0', b'POST / HTTP/1.1\r\nTransfer-Encoding: chunked', b'POST / HTTP/1.1\r\nContent-Length: -1',
                 b'POST /api/v1', b'POST / HTTP/1.1\r\nX-Big: ' + b'a' * 65536):
        with pytest.raises(ValueError):
            client.parse_request(head + b'\r\n\r\n{}')
    assert client.parse_request(b'post / HTTP/1.0\r\n\r\n')[0].method == b'POST'


def test_conversion_preserves_cards_and_native_undo(native):
    owner, service = native
    created = call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': 'convert', 'Back': 'answer'})
    target = call(service, 'noteTypes.create', name='Target', fields=[{'name': 'Q'}, {'name': 'A'}],
                  templates=[{'name': 'Card', 'questionHtml': '{{Q}}', 'answerHtml': '{{A}}'}])
    plan = call(service, 'notes.planConversion', source={'name': 'Basic'}, target={'id': target['id']})
    result = call(service, 'notes.convert', ids=[created['noteId']], target={'id': target['id']},
                  fields=[{'target': 'Q', 'source': 'Front'}, {'target': 'A', 'source': 'Back'}],
                  templates=[{'target': 'Card', 'source': 'Card 1'}], planToken=plan['token'])
    assert result['changedCount'] == 1
    converted = call(service, 'notes.get', id=created['noteId'])
    assert converted['fields'] == {'Q': 'convert', 'A': 'answer'}
    assert converted['cardIds'] == created['cardIds']
    call(service, 'collection.undo')
    assert call(service, 'notes.get', id=created['noteId'])['noteType']['name'] == 'Basic'


def test_answer_many_and_filtered_home_history(native):
    owner, service = native
    notes = [call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': str(index)}) for index in range(2)]
    predictions = [call(service, 'scheduling.predict', cardId=note['cardIds'][0]) for note in notes]
    outcome = call(service, 'scheduling.answerMany', answers=[{'cardId': prediction['cardId'], 'stateToken': prediction['stateToken'], 'rating': 'good'} for prediction in predictions])
    assert all('result' in item for item in outcome['items']), outcome
    call(service, 'scheduling.reset', cardIds=[note['cardIds'][0] for note in notes])
    call(service, 'scheduling.setDueDate', cardIds=[notes[0]['cardIds'][0]], days='2')
    call(service, 'scheduling.getDue', cardId=notes[0]['cardIds'][0])
    before = service.col.get_card(int(notes[1]['cardIds'][0])).queue
    # Unparseable days are a client error item, not an internal error.
    outcome = call(service, 'scheduling.setDueDate', cardIds=[notes[1]['cardIds'][0]], days='soon')
    assert outcome['items'][0]['error'] == ApiError('invalidParams', 'soon').record()
    assert service.col.get_card(int(notes[1]['cardIds'][0])).queue == before


def test_reset_applies_native_options(native):
    owner, service = native
    ids = [call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': 'reset ' + str(index)})['cardIds'][0] for index in range(2)]
    service.col.db.execute('update cards set type=2, queue=2, ivl=5, due=1, reps=3, lapses=1')
    logs = lambda: service.col.db.scalar('select count() from revlog')
    counts = compat.resets_counts()
    call(service, 'scheduling.reset', cardIds=[ids[0]], resetCounts=counts, log=False)
    card = service.col.get_card(int(ids[0]))
    assert card.type == 0
    # Review log options arrived in 2.1.39 and count resets in 2.1.50.
    if compat.at_least(2, 1, 39):
        assert logs() == 0
        call(service, 'scheduling.reset', cardIds=[ids[1]], log=True)
        assert logs() == 1
    if counts:
        assert (card.reps, card.lapses) == (0, 0)

def test_legacy_preset_changes_use_native_updates(native):
    owner, service = native
    legacy = Legacy(owner, service)
    config = legacy.call('getDeckConfig', {'deck': 'Default'})
    # Unchanged round trips, renames, and the documented partial config all succeed.
    assert legacy.call('saveDeckConfig', {'config': config})
    assert legacy.call('saveDeckConfig', {'config': {**config, 'name': 'Renamed'}})
    assert service.col.decks.get_config(1)['name'] == 'Renamed'
    assert legacy.call('saveDeckConfig', {'config': {'id': 1, 'new': {'perDay': 25}}})
    assert service.col.decks.get_config(1)['new']['perDay'] == 25
    assert service.col.decks.get_config(1)['rev']['perDay'] == config['rev']['perDay']
    # Filtered decks have no preset; the historical lookup returned the deck itself.
    did = service.col.decks.new_filtered('Filtered')
    filtered = legacy.call('getDeckConfig', {'deck': 'Filtered'})
    assert filtered['id'] == did and filtered['dyn']
    config = legacy.call('getDeckConfig', {'deck': 'Default'})
    config['new']['bury'] = True
    config['new']['order'] = 0
    config['rev']['perDay'] = 99
    assert legacy.call('saveDeckConfig', {'config': config})
    updated = legacy.call('getDeckConfig', {'deck': 'Default'})
    assert updated['new']['bury'] is True
    assert updated['new']['order'] == 0
    assert updated['rev']['perDay'] == 99
    # The historical README example carries keys Anki no longer stores.
    updated['new'].update(separate=True, ints=[3, 5, 7])
    updated['rev'].update(fuzz=0.05, minSpace=1)
    assert legacy.call('saveDeckConfig', {'config': updated})
    assert service.col.decks.get_config(1)['new']['ints'][:2] == [3, 5]
    # Every release stores the leech action; 2.1.41 and later also mix new cards.
    updated['lapse']['leechAction'] = 1 - updated['lapse']['leechAction']
    if 'newMix' in updated:
        updated['newMix'] = 2
    assert legacy.call('saveDeckConfig', {'config': updated})
    stored = service.col.decks.get_config(1)
    assert stored['lapse']['leechAction'] == updated['lapse']['leechAction']
    assert stored.get('newMix') == updated.get('newMix')
    updated['unsupported'] = 'new value'
    assert legacy.call('saveDeckConfig', {'config': updated}) is False


def test_packages_native_export_import(native, tmp_path):
    owner, service = native
    note = call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': 'package'})
    path = str(tmp_path / 'test.apkg')
    assert call(service, 'packages.export', deck={'name': 'Default'}, path=path)['path'] == path
    assert Path(path).stat().st_size > 0
    call(service, 'notes.delete', ids=[note['noteId']])
    assert call(service, 'packages.import', path=path) == {'completed': True}
    assert [service.col.get_note(id)['Front'] for id in service.col.find_notes('')] == ['package']


def test_http_multi_observes_completed_native_writes(admitted):
    owner, service, drain, work, notifications = admitted
    pending = owner.handler_async({'action': 'multi', 'version': 6, 'params': {'actions': [
        {'action': 'createDeck', 'version': 6, 'params': {'deck': 'Barrier'}},
        {'action': 'deckNames', 'version': 6}]}})
    assert not pending.done
    assert len(work) == 1
    drain()
    assert pending.done
    first, second = pending.value['result']
    assert first['error'] is None
    assert 'Barrier' in second['result']
    assert notifications


def test_execute_operation_waits_and_continues_after_errors(admitted):
    owner, service, drain, work, notifications = admitted
    request = {'jsonrpc': '2.0', 'id': 'test', 'method': 'api.execute', 'params': {'commands': [
        {'method': 'decks.create', 'params': {'name': 'Sequence'}},
        {'method': 'notes.get', 'params': {'id': '999'}},
        {'method': 'decks.list'}]}}
    response = owner.runtime.dispatcher.request(request)
    operation_id = response.value['result']['operationId']
    assert owner.runtime.operations.get(operation_id)['state'] == 'queued'
    drain()
    operation = owner.runtime.operations.get(operation_id)
    assert operation['state'] == 'succeeded'
    items = operation['result']['items']
    assert items[1]['error']['data']['type'] == 'notFound'
    assert any(deck['name'] == 'Sequence' for deck in items[2]['result'])
    assert notifications


def test_execute_without_collection_reports_it_unavailable(admitted, monkeypatch):
    import aqt
    owner, service, drain, work, notifications = admitted
    monkeypatch.setattr(aqt.mw, 'col', None)
    response = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': 'api.execute',
                                                 'params': {'commands': [{'method': 'decks.list'}]}})
    drain()
    operation = owner.runtime.operations.get(response.value['result']['operationId'])
    assert operation['result']['items'][0]['error']['data']['type'] == 'collectionUnavailable'


def test_media_rollback_removes_repeated_renamed_installs(native):
    from plugin.media import MediaTransaction
    _, service = native
    directory = Path(service.col.media.dir())
    (directory / 'shared.txt').write_bytes(b'old')
    transaction = MediaTransaction(service)
    first = transaction.install('shared.txt', b'new', collision='rename')
    # A batch can attach the same renamed content more than once.
    assert transaction.install('shared.txt', b'new', collision='rename') == first != 'shared.txt'
    assert transaction.rollback() == []
    assert sorted(path.name for path in directory.iterdir()) == ['shared.txt']
    assert (directory / 'shared.txt').read_bytes() == b'old'


def test_recoverable_media_journal_and_owned_rollback(native):
    from plugin.media import MediaTransaction
    owner, service = native
    service.store_bytes('owned.txt', b'original')
    service.store_bytes('unrelated.txt', b'keep')
    transaction = MediaTransaction(service)
    transaction.install('owned.txt', b'new')
    transaction.install('new.txt', b'new file')
    transaction.release()
    MediaTransaction.recover(service)
    directory = Path(service.col.media.dir())
    assert (directory / 'owned.txt').read_bytes() == b'original'
    assert not (directory / 'new.txt').exists()
    assert (directory / 'unrelated.txt').read_bytes() == b'keep'
    conflicted = MediaTransaction(service)
    conflicted.install('owned.txt', b'new')
    (directory / 'owned.txt').write_bytes(b'external change')
    conflicted.release()
    failures = MediaTransaction.recover(service)
    assert [failure['filename'] for failure in failures] == ['owned.txt']
    assert (directory / 'owned.txt').read_bytes() == b'external change'
    # The journal and its backup are kept aside, but never block later work.
    assert not conflicted.path.exists()
    assert conflicted.path.with_suffix('.unresolved').is_dir()
    assert MediaTransaction.recover(service) == []
    assert service.store_bytes('owned.txt', b'later', collision='replace')['filename'] == 'owned.txt'
    assert (directory / 'owned.txt').read_bytes() == b'later'
    # A note may reference an install whose journal never recorded the commit; keep that file.
    interrupted = MediaTransaction(service)
    interrupted.install('referenced.txt', b'used')
    call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'},
         fields={'Front': '<img src="referenced.txt">', 'Back': ''})
    interrupted.release()
    # Committed and acquisition-only journals need no restore; corrupt ones are quarantined.
    committed = MediaTransaction(service)
    committed.install('committed.txt', b'kept')
    committed.committed = True
    committed.persist()
    committed.release()
    journals = conflicted.path.parent
    (journals / 'acquiring').mkdir()
    (journals / 'corrupt').mkdir()
    (journals / 'corrupt' / 'manifest.json').write_text('{not json')
    failures = MediaTransaction.recover(service)
    assert [failure['journal'] for failure in failures] == ['corrupt']
    assert (directory / 'referenced.txt').read_bytes() == b'used'
    assert (directory / 'committed.txt').read_bytes() == b'kept'
    assert sorted(path.name for path in journals.iterdir()) == sorted([conflicted.path.name + '.unresolved', 'corrupt.unresolved'])


def test_media_recovery_runs_once_per_session(admitted, monkeypatch):
    from plugin.media import MediaTransaction
    owner, service, drain, work, notifications = admitted
    recovered = []
    monkeypatch.setattr(MediaTransaction, 'recover', lambda *args: recovered.append(args) or [])
    for _ in range(2):
        future = owner.runtime.background(lambda service: 'done')
        drain()
        assert future.value == 'done'
    assert len(recovered) == 1
    owner.runtime.invalidate_session()
    owner.runtime.background(lambda service: None)
    drain()
    assert len(recovered) == 2


def test_text_replacement_is_one_native_undo(native):
    owner, service = native
    for name in ['First', 'Second']:
        call(service, 'noteTypes.create', name=name, fields=[{'name': 'F'}],
             templates=[{'name': 'Card', 'questionHtml': '{{F}} old', 'answerHtml': '{{F}}'}])
    call(service, 'noteTypes.replaceText', find='old', replace='new', noteTypes=[{'name': 'First'}, {'name': 'Second'}])
    call(service, 'collection.undo')
    for name in ['First', 'Second']:
        assert 'old' in call(service, 'noteTypes.get', noteType={'name': name})['templates'][0]['questionHtml']


def test_cloze_native_validation_and_conversion(native):
    owner, service = native
    assert call(service, 'notes.validate', note={'noteType': {'name': 'Cloze'}, 'deck': {'name': 'Default'},
                                               'fields': {'Text': '{{c1::one}} and {{c2::two}}'}})['valid']
    created = call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'}, fields={'Front': 'convert to cloze'})
    plan = call(service, 'notes.planConversion', source={'name': 'Basic'}, target={'name': 'Cloze'})
    call(service, 'notes.convert', ids=[created['noteId']], target={'name': 'Cloze'},
         fields=plan['fields'], templates=plan['templates'], planToken=plan['token'])
    assert call(service, 'notes.get', id=created['noteId'])['noteType']['name'] == 'Cloze'


def test_v1_replacement_restores_original_after_native_failure(admitted, monkeypatch):
    import base64
    owner, service, drain, work, notifications = admitted
    service.store_bytes('replace.txt', b'original')
    original_write = service.col.media.write_data
    def fail_incoming(filename, data):
        if data == b'incoming':
            raise OSError('simulated native write failure after trash')
        return original_write(filename, data)
    monkeypatch.setattr(service.col.media, 'write_data', fail_incoming)
    response = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': 'media.store',
        'params': {'filename': 'replace.txt', 'source': {'data': base64.b64encode(b'incoming').decode()}, 'collision': 'replace'}})
    drain()
    operation = owner.runtime.operations.get(response.value['result']['operationId'])
    assert operation['state'] == 'failed'
    assert operation['error']['data']['type'] == 'ioError'
    assert operation['error']['data']['details']['rollbackFailures'] == []
    assert (Path(service.col.media.dir()) / 'replace.txt').read_bytes() == b'original'
    assert not list((Path(service.col.media.dir()).parent / '.anki-connect-media-journal').iterdir())


def test_nested_multi_preflights_exit_limits_and_shapes(admitted):
    owner, service, drain, work, notifications = admitted
    nested = lambda actions: {'action': 'multi', 'version': 6, 'params': {'actions': actions}}
    exit_request = {'action': 'guiExitAnki', 'version': 6}
    create = {'action': 'createDeck', 'version': 6, 'params': {'deck': 'Must not exist'}}
    too_deep = {'action': 'version'}
    for _ in range(18):
        too_deep = nested([too_deep])
    for actions in ([create, nested([exit_request]), {'action': 'version'}],
                    [create, too_deep], [create, nested([None])],
                    [create, {'action': 'multi', 'params': {'actions': {}}}]):
        response = owner.handler_async(nested(actions))
        assert response.done and response.value['error']
        assert not work and not owner.runtime.exit_requested
    assert service.col.decks.id_for_name('Must not exist') is None
    response = owner.handler_async(nested([{'action': 'version'}, nested([exit_request])]))
    drain()
    assert response.value['error'] is None
    assert owner.runtime.exit_requested


def test_new_per_day_minimum_round_trip(native):
    owner, service = native
    preset = call(service, 'deckPresets.update', preset={'id': '1'}, settings={'newPerDayMinimum': 7})
    assert preset['settings']['newPerDayMinimum'] == 7
    legacy = Legacy(owner, service)
    config = legacy.call('getDeckConfig', {'deck': 'Default'})
    assert config['newPerDayMinimum'] == 7
    config['newPerDayMinimum'] = 11
    assert legacy.call('saveDeckConfig', {'config': config})
    assert call(service, 'deckPresets.get', preset={'id': '1'})['settings']['newPerDayMinimum'] == 11


def test_template_usage_respects_native_token_rules(native):
    owner, service = native
    call(service, 'noteTypes.create', name='Usage', fields=[{'name': 'F'}, {'name': 'G'}],
         templates=[{'name': 'Normal', 'questionHtml': '<!-- {{G}} -->{{#G}}{{text:F}}{{/G}}',
                     'answerHtml': '{{=<% %>=}}<%^F%><%G%><%/F%><!-- <%F%> -->'}])
    assert call(service, 'noteTypes.getTemplateUsage', noteType={'name': 'Usage'}) == [
        {'templateName': 'Normal', 'questionFields': ['G', 'F'], 'answerFields': ['F', 'G']}]


def test_discovery_and_dispatch_agree_on_missing_native_capability(admitted, monkeypatch):
    owner, service, drain, work, notifications = admitted
    monkeypatch.setattr(service.col, 'update_note', None)
    methods = {item['name']: item for item in owner.runtime.describe()['methods']}
    assert not methods['notes.update']['available']
    assert 'update_note' in methods['notes.update']['reason']
    with pytest.raises(ApiError, match='update_note') as error:
        owner.runtime.invoke('notes.update', {})
    assert error.value.kind == 'unsupportedCapability'
    assert not work


@pytest.mark.skipif(not compat.editor_dialog_available(), reason='The custom editor needs Anki 2.1.50.')
def test_custom_editor_history_keeps_view_order_when_pruned(admitted):
    from plugin.edit import History
    owner, service, drain, work, notifications = admitted
    ids = [call(service, 'notes.create', noteType={'name': 'Basic'}, deck={'name': 'Default'},
                fields={'Front': front})['noteId'] for front in ('older', 'deleted', 'newer')]
    history = History()
    for id in reversed(ids):
        history.append(service.col.get_note(int(id)))
    service.col.remove_notes([int(ids[1])])
    history.remove_invalid_notes()
    assert history.note_ids == [int(ids[2]), int(ids[0])]


def test_unload_hook_invalidates_same_collection_identity(admitted):
    # Before 2.1.20 the profile hook ran by name as unloadProfile.
    profile_will_close = compat.gui_hook('profile_will_close')
    # Note history belongs to the custom editor, which needs Anki 2.1.50.
    history = SimpleNamespace(note_ids=[])
    if compat.editor_dialog_available():
        from plugin.edit import history
    owner, service, drain, work, notifications = admitted
    runtime = owner.runtime
    runtime.register_hooks()
    previous = runtime.current_session()
    runtime.tokens['old'] = None
    runtime.cursors['old'] = None
    history.note_ids.append(123)
    # Before 2.1.51 collections close only when the profile unloads.
    temporary = compat.gui_hook('collection_will_temporarily_close')
    try:
        if temporary is not None:
            temporary(service.col)
        else:
            profile_will_close()
        assert runtime.current_session() != previous
        assert not runtime.tokens and not runtime.cursors
        assert not history.note_ids or not compat.editor_dialog_available()
    finally:
        profile_will_close.remove(runtime.invalidate_session)
        if temporary is not None:
            temporary.remove(runtime.invalidate_session)


def test_execute_cancel_preserves_completed_outcomes(admitted):
    owner, service, drain, work, notifications = admitted
    runtime = owner.runtime
    handle = runtime.invoke('api.execute', {'commands': [
        {'method': 'decks.create', 'params': {'name': 'Committed prefix'}},
        {'method': 'decks.create', 'params': {'name': 'Cancelled suffix'}}]}).value
    runtime.operations.schedule.__self__.pop(0)()
    work.pop(0)()
    runtime.operations.cancel(handle['operationId'])
    drain()
    record = runtime.operations.get(handle['operationId'])
    assert record['state'] == 'cancelled'
    assert record['error']['data']['details']['items'][0]['result']['name'] == 'Committed prefix'
    assert service.col.decks.id_for_name('Cancelled suffix') is None


def test_bundled_contract_and_adapters_match_source():
    import json
    from plugin.contract import LEGACY_TARGETS
    from plugin.gui import Gui
    from plugin.legacy import HANDLERS
    from plugin.runtime import GUI_METHODS
    root = Path(__file__).resolve().parents[1]
    assert SCHEMA == json.loads((root / 'api-v1.schema.json').read_text(encoding='utf-8'))
    assert set(LEGACY_TARGETS) == set(AnkiConnect().legacy_actions())
    # AnkiConnect runs multi itself; Legacy handles every other declared action.
    assert set(HANDLERS) == set(AnkiConnect().legacy_actions()) - {'multi'}
    for targets in LEGACY_TARGETS.values():
        assert all(target in SCHEMA['x-methods'] for target in targets)
    specials = {'api.describe', 'api.execute', 'access.requestPermission', 'operations.get', 'operations.cancel', 'media.store'}
    for name in SCHEMA['x-methods'].keys() - specials:
        assert callable(getattr(Gui if name in GUI_METHODS else Services, name.replace('.', '_'), None)), name


def test_queued_gui_operation_rechecks_collection_work(admitted, monkeypatch):
    import aqt
    owner, service, drain, work, notifications = admitted
    invoked = []
    monkeypatch.setattr(owner.runtime.gui, 'execute', lambda *args, **kwargs: invoked.append(args))
    handle = owner.runtime.invoke('editors.openAdd', {}).value
    aqt.mw._background_op_count = 1
    drain()
    record = owner.runtime.operations.get(handle['operationId'])
    assert record['state'] == 'failed'
    assert record['error']['data']['type'] == 'busy'
    assert not invoked


def test_stale_queued_work_does_not_recover_media(admitted, monkeypatch):
    from plugin.media import MediaTransaction
    owner, service, drain, work, notifications = admitted
    recovered = []
    monkeypatch.setattr(MediaTransaction, 'recover', lambda *args: recovered.append(args))
    future = owner.runtime.background(lambda service: pytest.fail('stale work executed'))
    owner.runtime.invalidate_session()
    drain()
    assert future.error.kind == 'staleSession'
    assert not recovered


def test_operation_rejects_invalid_terminal_result():
    tasks = []
    operations = Operations(tasks.append)
    handle = operations.submit('media.store', None, lambda key: completed({'filename': 123}))
    tasks.pop(0)()
    record = operations.get(handle['operationId'])
    assert record['state'] == 'failed'
    assert record['error']['data']['type'] == 'internalError'
    assert 'result' not in record

def test_operations_limit_active_work_cancel_by_state_and_prune_results(monkeypatch):
    tasks, now = [], [1000.0]
    monkeypatch.setitem(SCHEMA['x-limits'], 'maxActiveOperations', 2)
    monkeypatch.setitem(SCHEMA['x-limits'], 'maxRetainedOperations', 1)
    operations = Operations(tasks.append, now=lambda: now[0])
    hanging, started = Deferred(), []
    queued = operations.submit('test', None, lambda key: started.append('queued'))['operationId']
    running = operations.submit('test', None, lambda key: started.append('running') or hanging)['operationId']
    with pytest.raises(ApiError) as caught:
        operations.submit('test', None, lambda key: None)
    assert caught.value.kind == 'busy'
    assert operations.cancel(queued) == {'requested': True}
    while tasks:
        tasks.pop(0)()
    # A queued cancellation never starts; a running one needs a cancellation hook.
    assert started == ['running']
    assert operations.get(queued)['state'] == 'cancelled' and operations.completions[queued].error.kind == 'cancelled'
    with pytest.raises(ApiError) as caught:
        operations.cancel(running)
    assert caught.value.kind == 'unsupportedCapability'
    now[0] += 1
    hanging.resolve({'done': True})
    assert operations.cancel(running) == {'requested': False}
    # Only the newest terminal record is kept once the retained limit is exceeded.
    with pytest.raises(ApiError) as caught:
        operations.get(queued)
    assert caught.value.kind == 'notFound'
    assert operations.get(running)['result'] == {'done': True}
    now[0] += SCHEMA['x-limits']['operationRetentionSeconds'] + 1
    with pytest.raises(ApiError):
        operations.get(running)
    assert not operations.completions and not operations.records


def test_deferred_runs_every_callback_when_one_fails():
    pending = Deferred()
    seen = []
    def broken(source):
        raise RuntimeError('callback bug')
    pending.then(broken).then(lambda source: seen.append(source.value))
    with pytest.raises(RuntimeError, match='callback bug'):
        pending.resolve('reply')
    assert seen == ['reply']


def test_missing_addon_configuration_uses_shipped_defaults(admitted, monkeypatch):
    import aqt
    from plugin import util
    monkeypatch.setattr(aqt.mw.addonManager, 'getConfig', lambda module: None)
    assert util.setting('webBindAddress') == util.DEFAULT_CONFIG['webBindAddress']
    assert util.setting('apiKey') is None
    monkeypatch.setattr(aqt.mw.addonManager, 'getConfig', lambda module: {'webBindPort': 9876})
    assert util.setting('webBindPort') == 9876
    assert util.setting('webBacklog') == util.DEFAULT_CONFIG['webBacklog']


def test_legacy_browser_reply_waits_for_gui_initialization(admitted, monkeypatch):
    from plugin.protocol import Deferred
    owner, service, drain, work, notifications = admitted
    browser_ready = Deferred()
    monkeypatch.setattr(owner.runtime.gui, 'execute', lambda *args, **kwargs: browser_ready)
    reply = owner.handler_async({'action': 'guiBrowse', 'version': 6, 'params': {'query': ''}})
    assert not reply.done
    browser_ready.resolve({})
    assert reply.value == {'result': [], 'error': None}


def test_note_type_delete_unused_reports_items_and_removes_type(native):
    owner, service = native
    model = call(service, 'noteTypes.create', name='Disposable', fields=[{'name': 'Front'}],
                 templates=[{'name': 'Card', 'questionHtml': '{{Front}}', 'answerHtml': '{{Front}}'}])
    note = call(service, 'notes.create', noteType={'id': model['id']}, deck={'name': 'Default'}, fields={'Front': 'x'})
    in_use = call(service, 'noteTypes.deleteUnused', noteTypes=[{'id': model['id']}])
    assert in_use['items'][0]['error']['data']['type'] == 'conflict'
    assert service.col.models.get(int(model['id'])) is not None
    call(service, 'notes.delete', ids=[note['noteId']])
    deleted = call(service, 'noteTypes.deleteUnused', noteTypes=[{'name': 'Disposable'}])
    assert deleted == {'items': [{'index': 0, 'result': {'changed': True}}]}
    assert service.col.models.get(int(model['id'])) is None


def test_note_type_names_differing_only_in_case_are_duplicates(native):
    # Anki would save the second name as "front+" or "card+" without an error.
    owner, service = native
    card = {'name': 'Card', 'questionHtml': '{{Front}}', 'answerHtml': '{{Front}}'}
    for fields, templates in [([{'name': 'Front'}, {'name': 'front'}], [card]),
                              ([{'name': 'Front'}, {'name': 'Maße'}, {'name': 'MASSE'}], [card]),
                              ([{'name': 'Front'}], [card, {**card, 'name': 'CARD', 'questionHtml': '{{Front}}2'}])]:
        with pytest.raises(ApiError) as error:
            call(service, 'noteTypes.create', name='Cased', fields=fields, templates=templates)
        assert error.value.kind == 'validationFailed'
    assert service.col.models.by_name('Cased') is None
    for edit in [{'op': 'addField', 'field': {'name': 'front'}},
                 {'op': 'updateField', 'name': 'Back', 'patch': {'name': 'FRONT'}},
                 {'op': 'addTemplate', 'template': {'name': 'card 1', 'questionHtml': '{{Back}}', 'answerHtml': '{{Front}}'}}]:
        with pytest.raises(ApiError) as error:
            call(service, 'noteTypes.editStructure', noteType={'name': 'Basic'}, edits=[edit])
        assert error.value.kind == 'validationFailed'
    basic = call(service, 'noteTypes.get', noteType={'name': 'Basic'})
    assert [field['name'] for field in basic['fields']] == ['Front', 'Back']
    assert [template['name'] for template in basic['templates']] == ['Card 1']
    # Changing only the case of one field's own name is still allowed.
    renamed = call(service, 'noteTypes.editStructure', noteType={'name': 'Basic'},
                   edits=[{'op': 'updateField', 'name': 'Back', 'patch': {'name': 'BACK'}}])
    assert [field['name'] for field in renamed['fields']] == ['Front', 'BACK']


def test_note_type_name_identity_matches_anki(native):
    # Anki saves a repeated name with "+" appended instead of failing.
    owner, service = native
    models = service.col.models
    cases = [(True, 'Front', 'front'), (True, 'Maße', 'MASSE'), (True, '\u00e9', 'e\u0301'),
             (True, 'Front', ' Front\u00a0'), (True, 'Front', 'Fr:o{n}t"'), (True, 'Front', '# ^/Front'),
             (True, 'Front', 'Front#'), (True, 'Front', 'Fr ont'), (True, '\u0130', 'i'),
             (False, 'Card', 'card'), (False, '\u00e9', 'e\u0301'), (False, 'Card', 'Card '), (False, 'Card', 'Ca:rd')]
    for index, (is_field, first, second) in enumerate(cases):
        model = models.new('Identity ' + str(index))
        for name in [first, second] if is_field else ['Z']:
            models.add_field(model, models.new_field(name))
        for position, name in enumerate(['Z'] if is_field else [first, second]):
            template = models.new_template(name)
            template['qfmt'], template['afmt'] = ('{{Z}}' if is_field else '{{Z}}' + str(position)), '{{FrontSide}}'
            models.add_template(model, template)
        if is_field:
            models.add_field(model, models.new_field('Z'))
        saved = models.get(models.add_dict(model).id)['flds' if is_field else 'tmpls']
        anki_repeats = saved[1]['name'].endswith('+')
        # Before 2.1.28 Anki stored structure names verbatim, so AnkiConnect applies the 2.1.28 rules itself.
        if compat.release() < (2, 1, 28):
            assert not anki_repeats
            continue
        assert anki_repeats == (structure_name_key(first, is_field) == structure_name_key(second, is_field)), (first, second)
    # Before 2.1.41 Anki kept leading "#", "^" and "/" in field names.
    name = ' #back' if compat.release() >= (2, 1, 41) else ' back'
    for edit, message in [({'op': 'addField', 'field': {'name': name}}, 'Duplicate field name: "' + name + '" is the same as "Back" in Anki.'),
                          ({'op': 'removeTemplate', 'name': 'Card 1'}, 'A note type must keep at least one template.')]:
        with pytest.raises(ApiError) as error:
            call(service, 'noteTypes.editStructure', noteType={'name': 'Basic'}, edits=[edit])
        assert (error.value.kind, str(error.value)) == ('validationFailed', message)
    with pytest.raises(ApiError) as error:
        call(service, 'noteTypes.create', name='Spaced', fields=[{'name': 'Front'}, {'name': 'Front '}],
             templates=[{'name': 'Card', 'questionHtml': '{{Front}}', 'answerHtml': '{{Front}}'}])
    assert str(error.value) == 'Duplicate field name: "Front " is the same as "Front" in Anki.'
