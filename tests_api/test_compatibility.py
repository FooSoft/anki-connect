"""Compatibility workflows against real Anki collections, not mocked services."""
import base64
import datetime
import hashlib
import inspect
import json
from pathlib import Path
import time

import pytest

from plugin import compat
from plugin.legacy import Legacy
from plugin.protocol import ApiError, timestamp
from tests_api.helpers import call


def old(native, action, **params):
    owner, service = native
    return Legacy(owner, service).call(*owner.resolve_action(action, params))


def note_input(front, **extra):
    return {'noteType': {'name': 'Basic'}, 'deck': {'name': 'Default'},
            'fields': {'Front': front, 'Back': 'answer'}, **extra}


def legacy_note(front):
    return {'modelName': 'Basic', 'deckName': 'Default', 'fields': {'Front': front, 'Back': 'answer'}}


@pytest.mark.parametrize('scope_options', [{}, {'deckName': None}, {'deckName': 'Default'},
                                          {'deckName': 'Other'}, {'deckName': 'Missing'}])
def test_legacy_yomitan_deck_scope_defaults_and_mining(native, scope_options):
    import copy
    owner, service = native
    old(native, 'createDeck', deck='Other')
    old(native, 'addNote', note=legacy_note('existing'))
    source = {**legacy_note('existing'), 'options': {
        'allowDuplicate': False, 'duplicateScope': 'deck', 'duplicateScopeOptions': {
            'checkChildren': False, 'checkAllModels': False, **scope_options}}}
    original = copy.deepcopy(source)
    # Yomitan's duplicate probe strips all but the first field.
    probe = copy.deepcopy(source)
    probe['fields'].pop('Back')
    original_probe = copy.deepcopy(probe)
    # A missing scope deck cannot contain duplicates and is not created.
    expected = ({'canAdd': True} if scope_options.get('deckName') in ('Other', 'Missing') else
                {'canAdd': False, 'error': 'cannot create note because it is a duplicate'})
    assert old(native, 'canAddNoteWithErrorDetail', note=probe) == expected
    assert old(native, 'canAddNotesWithErrorDetail', notes=[probe]) == [expected]
    assert old(native, 'canAddNotes', notes=[probe]) == [expected['canAdd']]
    assert probe == original_probe
    assert source == original
    # Yomitan allows duplicates on the actual mining request. The translated
    # options still need to pass schema validation before native creation.
    source['options']['allowDuplicate'] = True
    original = copy.deepcopy(source)
    id = old(native, 'addNote', note=source)
    ids = old(native, 'addNotes', notes=[source])
    assert source == original
    for note_id in [id, *ids]:
        note = service.col.get_note(note_id)
        assert note['Front'] == 'existing' and note['Back'] == 'answer'
        assert service.col.decks.name(note.cards()[0].did) == 'Default'
    assert service.col.note_count() == 3
    assert service.col.decks.id_for_name('Missing') is None
    # Null names remain invalid in v1; only the legacy shorthand is normalized.
    with pytest.raises(ApiError) as caught:
        call(service, 'notes.validate', note=note_input('v1', duplicates={
            'scope': 'deck', 'deck': {'name': None}}))
    assert caught.value.kind == 'invalidParams'


@pytest.mark.parametrize('failure,message', [
    ('duplicate', 'cannot create note because it is a duplicate'),
    ('empty', 'cannot create note because it is empty'),
    ('model', 'model was not found: Missing'),
    ('deck', 'deck was not found: Missing'),
])
def test_legacy_note_errors_keep_client_compatible_wording(native, failure, message):
    owner, service = native
    old(native, 'addNote', note=legacy_note('existing'))
    source = legacy_note('existing' if failure == 'duplicate' else '' if failure == 'empty' else 'new')
    # Yomitan sends only the first field when checking for duplicates.
    source['fields'].pop('Back')
    if failure in ('model', 'deck'):
        source['modelName' if failure == 'model' else 'deckName'] = 'Missing'
    expected = {'canAdd': False, 'error': message}
    assert old(native, 'canAddNoteWithErrorDetail', note=source) == expected
    assert old(native, 'canAddNotesWithErrorDetail', notes=[source]) == [expected]
    assert old(native, 'canAddNote', note=source) is False
    assert old(native, 'canAddNotes', notes=[source]) == [False]
    for action, params in [('addNote', {'note': source}), ('addNotes', {'notes': [legacy_note('new'), source]})]:
        with pytest.raises(ApiError) as caught:
            old(native, action, **params)
        assert str(caught.value) == (str([message]) if action == 'addNotes' else message)
    assert service.col.note_count() == 1
    if failure == 'duplicate':
        result = call(service, 'notes.validate', note=note_input('existing'))
        assert result['issues'] == [{'type': 'duplicate', 'message': 'A matching note exists.'}]
        assert result['duplicateNoteIds']
        with pytest.raises(ApiError) as caught:
            call(service, 'notes.create', **note_input('existing'))
        assert str(caught.value) == 'Note cannot be created.'


def test_legacy_empty_note_error_names_unknown_fields(native):
    owner, service = native
    source = {'modelName': 'Basic', 'deckName': 'Default', 'fields': {'Question': 'a', 'back': 'b'}}
    message = 'cannot create note because it is empty (unknown fields for model "Basic": "Question")'
    assert old(native, 'canAddNoteWithErrorDetail', note=source) == {'canAdd': False, 'error': message}
    for action, params in [('addNote', {'note': source}), ('addNotes', {'notes': [legacy_note('new'), source]})]:
        with pytest.raises(ApiError) as caught:
            old(native, action, **params)
        assert str(caught.value) == (str([message]) if action == 'addNotes' else message)
    assert service.col.note_count() == 0


def test_legacy_batch_duplicate_details_and_v1_empty_question_policy(native):
    owner, service = native
    with pytest.raises(ApiError) as caught:
        old(native, 'addNotes', notes=[legacy_note('batch'), legacy_note('batch')])
    assert str(caught.value) == "['cannot create note because it is a duplicate']"
    assert caught.value.details['items'][0]['error']['data']['details']['issues'][0]['type'] == 'duplicate'
    model = service.col.models.by_name('Basic')
    model['tmpls'][0]['qfmt'] = '{{Back}}'
    service.col.models.save(model)
    # Legacy creation falls back to a card (test_yomitan); v1 keeps explicit validation.
    probe = {**note_input('different first field'), 'fields': {'Front': 'different', 'Back': ''}}
    assert call(service, 'notes.validate', note=probe)['issues'] == [
        {'type': 'emptyQuestions', 'message': 'All generated questions are empty.'}]


@pytest.mark.parametrize('options', [{'duplicateScope': 'deck'},
                                     {'duplicateScopeOptions': {'checkAllModels': True}}])
def test_legacy_scoped_duplicate_checks_skip_native_cloze_validation(native, options):
    # Saladict and Yomitan use these options. The historical first-field
    # duplicate path never reported Anki's cloze-only validation failures.
    owner, service = native
    # Only Text is shared by every Cloze version; 2.1.15 calls Back Extra "Extra".
    cloze = lambda text: {'modelName': 'Cloze', 'deckName': 'Default',
                          'fields': {'Text': text}, 'options': options}
    plain = cloze('no deletion')
    assert old(native, 'canAddNoteWithErrorDetail', note=plain) == {'canAdd': True}
    assert old(native, 'canAddNotes', notes=[plain]) == [True]
    id = old(native, 'addNote', note=plain)
    assert service.col.get_note(id).card_ids()
    assert old(native, 'addNotes', notes=[cloze('another')])[0]
    # Duplicate and empty first-field outcomes keep their legacy wording.
    assert old(native, 'canAddNoteWithErrorDetail', note=cloze('no deletion')) == {
        'canAdd': False, 'error': 'cannot create note because it is a duplicate'}
    assert old(native, 'canAddNoteWithErrorDetail', note=cloze('')) == {
        'canAdd': False, 'error': 'cannot create note because it is empty'}
    # The default collection scope keeps Anki's complete field check.
    default = {**cloze('default scope'), 'options': {}}
    assert old(native, 'canAddNoteWithErrorDetail', note=default) == {
        'canAdd': False, 'error': 'cannot create note for unknown reason'}
    # The private option cannot be supplied through v1.
    from plugin.services import LEGACY_SKIP_CLOZE
    with pytest.raises(ApiError) as caught:
        call(service, 'notes.validate', note={**note_input('v1'), LEGACY_SKIP_CLOZE: True})
    assert caught.value.kind == 'invalidParams'


def test_legacy_searches_keep_native_result_order(native):
    # Raycast pages findCards results in the order returned; v1 sorts for cursors.
    owner, service = native
    old(native, 'createDeck', deck='Z')
    first = old(native, 'addNote', note={**legacy_note('a'), 'deckName': 'Z'})
    second = old(native, 'addNote', note=legacy_note('b'))
    query = 'deck:Default or deck:Z'
    cards = list(service.col.find_cards(query))
    # Before 2.1.24 the Python finder returned ascending ids.
    rust_search = compat.release() >= (2, 1, 24)
    assert cards == sorted(cards, reverse=rust_search)
    assert old(native, 'findCards', query=query) == cards
    notes = [second, first] if rust_search else [first, second]
    assert old(native, 'findNotes', query=query) == list(service.col.find_notes(query)) == notes
    assert [note['noteId'] for note in old(native, 'notesInfo', query=query)] == notes
    with pytest.raises(ApiError) as caught:
        # Before 2.1.36 an unbalanced "(" was accepted; an unterminated quote fails everywhere.
        old(native, 'findNotes', query='deck:"')
    assert caught.value.kind == 'invalidSearch'


@pytest.mark.parametrize('options,label', [
    ({'allowDuplicate': 'sometimes'}, 'allowDuplicate'),
    ({'duplicateScopeOptions': {'checkChildren': 'no children'}}, 'duplicateScopeOptions.checkChildren'),
    ({'duplicateScopeOptions': {'checkAllModels': 2}}, 'duplicateScopeOptions.checkAllModels'),
])
def test_legacy_duplicate_option_errors(native, options, label):
    source = {**legacy_note('new'), 'options': options}
    message = 'option parameter "' + label + '" must be boolean'
    assert old(native, 'canAddNoteWithErrorDetail', note=source) == {'canAdd': False, 'error': message}
    with pytest.raises(ApiError) as caught:
        old(native, 'addNote', note=source)
    assert str(caught.value) == message


@pytest.mark.parametrize('action,params,message', [
    ('modelFieldNames', {'modelName': 'Missing'}, 'model was not found: Missing'),
    ('modelNameFromId', {'modelId': 999}, 'model was not found: 999'),
    ('findModelsByName', {'modelNames': ['Missing']}, 'model was not found: Missing'),
    ('findModelsById', {'modelIds': [999]}, 'model was not found: 999'),
    ('deckNameFromId', {'deckId': 999}, 'deck was not found: 999'),
    ('getDecks', {'cards': [999]}, 'Card was not found: 999'),
    ('modelFieldRename', {'modelName': 'Basic', 'oldFieldName': 'Missing', 'newFieldName': 'New'},
     'field was not found in Basic: Missing'),
    ('modelTemplateRemove', {'modelName': 'Basic', 'templateName': 'Missing'},
     'template was not found in Basic: Missing'),
    ('modelFieldSetFont', {'modelName': 'Basic', 'fieldName': 'Front', 'font': 1}, 'font should be a string: 1'),
    ('modelFieldSetFontSize', {'modelName': 'Basic', 'fieldName': 'Front', 'fontSize': 'big'},
     'fontSize should be an integer: big'),
    ('modelFieldSetDescription', {'modelName': 'Basic', 'fieldName': 'Front', 'description': 1},
     'description should be a string: 1'),
    ('createModel', {'modelName': 'Basic', 'inOrderFields': ['Front'],
                     'cardTemplates': [{'Name': 'Card', 'Front': '{{Front}}', 'Back': '{{Front}}'}]},
     'Model name already exists'),
    ('createModel', {'modelName': 'New', 'inOrderFields': [], 'cardTemplates': []},
     'Must provide at least one field for inOrderFields'),
    ('createModel', {'modelName': 'New', 'inOrderFields': ['Front'], 'cardTemplates': []},
     'Must provide at least one card for cardTemplates'),
    ('updateNote', {'note': {'id': 999}}, 'Must provide a "fields" or "tags" property.'),
    ('updateNoteFields', {'note': {'id': 999, 'fields': {'Front': 'new'}}}, 'Note was not found: 999'),
    ('updateNoteTags', {'note': 999, 'tags': [1]}, 'Must provide tags as a list of strings'),
    ('updateNoteModel', {'note': {}}, 'Note ID is required'),
    ('updateNoteModel', {'note': {'id': 999}}, 'Model name is required'),
    ('updateNoteModel', {'note': {'id': 999, 'modelName': 'Basic'}}, 'Fields must be provided as a dictionary'),
    ('addNote', {'note': {'deckName': 'Default', 'fields': {'Front': 'a'}}}, 'Model name is required'),
    ('addNote', {'note': {'modelName': 'Basic', 'fields': {'Front': 'a'}}}, 'Deck name is required'),
    ('notesInfo', {}, 'Must provide either "notes" or a "query"'),
    ('deleteDecks', {'decks': ['Default']},
     "Since Anki 2.1.28 it's not possible to delete decks without deleting cards as well"),
    ('apiReflect', {'scopes': 1}, 'scopes has invalid value'),
    ('apiReflect', {'scopes': ['actions'], 'actions': 1}, 'actions has invalid value'),
    ('storeMediaFile', {'filename': 'missing.txt'}, 'You must provide a "data", "path", or "url" field.'),
])
def test_legacy_shared_errors_keep_historical_wording(native, action, params, message):
    with pytest.raises(ApiError) as caught:
        old(native, action, **params)
    assert str(caught.value) == message


@pytest.mark.parametrize('action,params,message', [
    ('createModel', {'modelName': 'New', 'inOrderFields': ['Front', 'front'],
                     'cardTemplates': [{'Front': '{{Front}}', 'Back': '{{Front}}'}]},
     'Duplicate field name: "front" is the same as "Front" in Anki.'),
    ('modelFieldAdd', {'modelName': 'Basic', 'fieldName': 'Front '}, 'Duplicate field name: "Front " is the same as "Front" in Anki.'),
    ('modelFieldRename', {'modelName': 'Basic', 'oldFieldName': 'Back', 'newFieldName': 'front'},
     'Duplicate field name: "front" is the same as "Front" in Anki.'),
    ('modelTemplateAdd', {'modelName': 'Basic', 'template': {'Name': 'card 1', 'Front': '{{Back}}', 'Back': '{{Front}}'}},
     'Duplicate template name: "card 1" is the same as "Card 1" in Anki.'),
    ('modelTemplateRename', {'modelName': 'Basic (and reversed card)', 'oldTemplateName': 'Card 2', 'newTemplateName': 'CARD 1'},
     'Duplicate template name: "CARD 1" is the same as "Card 1" in Anki.'),
])
def test_legacy_rejects_names_anki_would_repeat(native, action, params, message):
    with pytest.raises(ApiError) as caught:
        old(native, action, **params)
    assert str(caught.value) == message
    assert old(native, 'modelFieldNames', modelName='Basic') == ['Front', 'Back']
    assert list(old(native, 'modelTemplates', modelName='Basic')) == ['Card 1']
    assert old(native, 'modelNames').count('New') == 0


def test_legacy_model_conversion_missing_target_error(native):
    id = old(native, 'addNote', note=legacy_note('convert'))
    with pytest.raises(ApiError) as caught:
        old(native, 'updateNoteModel', note={'id': id, 'modelName': 'Missing', 'fields': {'Front': 'new'}})
    assert str(caught.value) == "Model 'Missing' not found"
    assert native[1].col.get_note(id)['Front'] == 'convert'


def test_v1_bulk_reads_validation_and_atomic_creation(native):
    owner, service = native
    inputs = [note_input('first'), note_input('second')]
    checks = call(service, 'notes.validateMany', notes=inputs)['items']
    assert all(item['result']['valid'] for item in checks)
    created = call(service, 'notes.createMany', notes=inputs, atomic=True)['items']
    ids = [item['result']['noteId'] for item in created]
    cards = [item['result']['cardIds'][0] for item in created]
    records = call(service, 'notes.getMany', ids=[ids[1], '999', ids[0]])['items']
    assert records[0]['result']['fields']['Front'] == 'second'
    assert records[1]['error']['data']['type'] == 'notFound'
    assert records[2]['result']['id'] == ids[0]
    records = call(service, 'cards.getMany', ids=[cards[0], '999'])['items']
    assert records[0]['result']['noteId'] == ids[0]
    assert records[1]['error']['data']['type'] == 'notFound'
    assert not call(service, 'notes.validateMany', notes=[inputs[0]])['items'][0]['result']['valid']
    partial = call(service, 'notes.createMany', notes=[note_input('third'), inputs[0]])['items']
    assert 'result' in partial[0] and partial[1]['error']['data']['type'] == 'validationFailed'
    assert service.col.note_count() == 3
    assert set(call(service, 'cards.search', query='note:Basic')['ids']) == {
        str(id) for id in service.col.find_cards('note:Basic')}


@pytest.mark.parametrize('rating,ease', [('again', 1), ('hard', 2), ('good', 3), ('easy', 4)])
def test_scheduler_rating_matches_native_review_history(native, rating, ease):
    owner, service = native
    created = call(service, 'notes.create', **note_input(rating))
    card = created['cardIds'][0]
    prediction = call(service, 'scheduling.predict', cardId=card)
    answered = call(service, 'scheduling.answer', cardId=card, rating=rating, stateToken=prediction['stateToken'])
    assert service.col.db.scalar('select ease from revlog where id=?', int(answered['reviewId'])) == ease
    assert call(service, 'reviews.list', cardIds=[card])['items'][0]['rating'] == rating


def test_v1_empty_notes_and_native_tag_registry(native):
    owner, service = native
    created = call(service, 'notes.create', **note_input('will become empty', tags=['keep']))
    call(service, 'notes.update', id=created['noteId'], patch={'fields': {'Front': '', 'Back': ''}})
    for criterion in ('allFieldsEmpty', 'allQuestionsEmpty'):
        assert call(service, 'notes.findEmpty', criterion=criterion)['ids'] == [created['noteId']]
    assert call(service, 'notes.findEmpty', criterion='noCards')['ids'] == []
    with pytest.raises(ApiError) as failure:
        call(service, 'notes.findEmpty', criterion='noCards', query='prop:invalid')
    assert failure.value.kind == 'invalidSearch'
    assert 'keep' in call(service, 'tags.list')
    call(service, 'notes.delete', ids=[created['noteId']])
    call(service, 'tags.deleteUnused')
    assert 'keep' not in call(service, 'tags.list')


def test_v1_move_suspend_and_advanced_card_metadata(native):
    owner, service = native
    created = call(service, 'notes.create', **note_input('move'))
    card = created['cardIds'][0]
    deck = call(service, 'decks.create', name='Destination')
    moved = call(service, 'cards.move', ids=[card, card, '999'], deck={'id': deck['id']})['items']
    assert moved[0]['result']['changed'] and moved[1]['result']['changed']
    assert moved[2]['error']['data']['type'] == 'notFound'
    assert service.col.get_card(int(card)).did == int(deck['id'])
    assert call(service, 'cards.setSuspended', ids=[card], suspended=True)['items'][0]['result']['changed']
    assert call(service, 'scheduling.get', cardId=card)['queue'] == 'suspended'
    assert not call(service, 'cards.setSuspended', ids=[card], suspended=True)['items'][0]['result']['changed']
    call(service, 'cards.setSuspended', ids=[card], suspended=False)
    assert call(service, 'scheduling.get', cardId=card)['queue'] == 'new'
    patch = {'sm2EasePermille': 2300, 'repetitions': 9, 'lapses': 2}
    if not hasattr(service.col.get_card(int(card)), 'custom_data'):
        with pytest.raises(ApiError, match='custom data') as unsupported:
            call(service, 'advanced.cards.update', cardId=card, patch={**patch, 'customData': '{"x":1}'})
        assert unsupported.value.kind == 'unsupportedCapability'
        assert service.col.get_card(int(card)).reps == 0
    else:
        patch['customData'] = '{"x":1}'
    updated = call(service, 'advanced.cards.update', cardId=card, patch=patch)
    assert updated['scheduling']['sm2EasePermille'] == 2300
    stored = service.col.get_card(int(card))
    assert (stored.reps, stored.lapses, getattr(stored, 'custom_data', '{"x":1}')) == (9, 2, '{"x":1}')
    if hasattr(stored, 'custom_data'):
        with pytest.raises(ApiError, match='JSON object'):
            call(service, 'advanced.cards.update', cardId=card, patch={'customData': '[]'})
    with pytest.raises(ApiError, match='Coupled scheduler'):
        call(service, 'advanced.cards.update', cardId=card, patch={'remainingSteps': 1})


def test_v1_deck_rename_and_preset_listing(native):
    owner, service = native
    deck = call(service, 'decks.create', name='Original')
    renamed = call(service, 'decks.update', deck={'id': deck['id']}, name='Renamed')
    assert renamed['id'] == deck['id'] and renamed['name'] == 'Renamed'
    assert call(service, 'decks.get', deck={'name': 'Renamed'}) == renamed
    assert service.col.decks.by_name('Original') is None
    with pytest.raises(ApiError, match='name exists'):
        call(service, 'decks.update', deck={'id': deck['id']}, name='Default')
    presets = call(service, 'deckPresets.list')
    assert any(preset['id'] == '1' for preset in presets)


@pytest.mark.parametrize('public,value,native_field,native_name', [
    ('newInsertOrder', 'random', 'new_card_insert_order', 'NEW_CARD_INSERT_ORDER_RANDOM'),
    ('newGatherOrder', 'deck', 'new_card_gather_priority', 'NEW_CARD_GATHER_PRIORITY_DECK'),
    ('newGatherOrder', 'deckThenRandomNotes', 'new_card_gather_priority', 'NEW_CARD_GATHER_PRIORITY_DECK_THEN_RANDOM_NOTES'),
    ('newGatherOrder', 'lowestPosition', 'new_card_gather_priority', 'NEW_CARD_GATHER_PRIORITY_LOWEST_POSITION'),
    ('newGatherOrder', 'highestPosition', 'new_card_gather_priority', 'NEW_CARD_GATHER_PRIORITY_HIGHEST_POSITION'),
    ('newGatherOrder', 'randomNotes', 'new_card_gather_priority', 'NEW_CARD_GATHER_PRIORITY_RANDOM_NOTES'),
    ('newGatherOrder', 'randomCards', 'new_card_gather_priority', 'NEW_CARD_GATHER_PRIORITY_RANDOM_CARDS'),
    ('newSortOrder', 'templateThenRandom', 'new_card_sort_order', 'NEW_CARD_SORT_ORDER_TEMPLATE_THEN_RANDOM'),
    ('newMix', 'afterReviews', 'new_mix', 'REVIEW_MIX_AFTER_REVIEWS'),
    ('dayLearningMix', 'beforeReviews', 'interday_learning_mix', 'REVIEW_MIX_BEFORE_REVIEWS'),
    ('reviewOrder', 'day', 'review_order', 'REVIEW_CARD_ORDER_DAY'),
    ('reviewOrder', 'dayThenDeck', 'review_order', 'REVIEW_CARD_ORDER_DAY_THEN_DECK'),
    ('reviewOrder', 'deckThenDay', 'review_order', 'REVIEW_CARD_ORDER_DECK_THEN_DAY'),
    ('reviewOrder', 'intervalAscending', 'review_order', 'REVIEW_CARD_ORDER_INTERVALS_ASCENDING'),
    ('reviewOrder', 'intervalDescending', 'review_order', 'REVIEW_CARD_ORDER_INTERVALS_DESCENDING'),
    ('reviewOrder', 'easeAscending', 'review_order', 'REVIEW_CARD_ORDER_EASE_ASCENDING'),
    ('reviewOrder', 'easeDescending', 'review_order', 'REVIEW_CARD_ORDER_EASE_DESCENDING'),
    ('reviewOrder', 'retrievabilityAscending', 'review_order', 'REVIEW_CARD_ORDER_RETRIEVABILITY_ASCENDING'),
    ('reviewOrder', 'retrievabilityDescending', 'review_order', 'REVIEW_CARD_ORDER_RETRIEVABILITY_DESCENDING'),
    ('reviewOrder', 'relativeOverdueness', 'review_order', 'REVIEW_CARD_ORDER_RELATIVE_OVERDUENESS'),
    ('reviewOrder', 'random', 'review_order', 'REVIEW_CARD_ORDER_RANDOM'),
    ('reviewOrder', 'added', 'review_order', 'REVIEW_CARD_ORDER_ADDED'),
    ('reviewOrder', 'reverseAdded', 'review_order', 'REVIEW_CARD_ORDER_REVERSE_ADDED'),
    ('leechAction', 'suspend', 'leech_action', 'LEECH_ACTION_SUSPEND'),
    ('questionAction', 'showReminder', 'question_action', 'QUESTION_ACTION_SHOW_REMINDER'),
    ('answerAction', 'hard', 'answer_action', 'ANSWER_ACTION_ANSWER_HARD'),
])
def test_preset_enums_match_native_semantics(native, public, value, native_field, native_name):
    owner, service = native
    reason = service.runtime.capability_reason('deckPresets.update', service.col)
    if reason:
        pytest.skip(reason)
    fields = service.col._backend.get_deck_config(1).config.DESCRIPTOR.fields_by_name
    if native_field not in fields or native_name not in fields[native_field].enum_type.values_by_name:
        # Older releases lack the option; it is rejected rather than stored as an unknown number.
        with pytest.raises(ApiError) as caught:
            call(service, 'deckPresets.update', preset={'id': '1'}, settings={public: value})
        assert caught.value.kind == 'unsupportedCapability'
        return
    updated = call(service, 'deckPresets.update', preset={'id': '1'}, settings={public: value})
    assert updated['settings'][public] == value
    config = service.col._backend.get_deck_config(1).config
    descriptor = config.DESCRIPTOR.fields_by_name[native_field].enum_type
    assert getattr(config, native_field) == descriptor.values_by_name[native_name].number


def test_v1_note_type_metadata_and_rendering(native):
    owner, service = native
    model = call(service, 'noteTypes.create', name='Metadata', fields=[{'name': 'Q'}, {'name': 'A'}],
                 templates=[{'name': 'Card', 'questionHtml': '{{Q}}', 'answerHtml': '{{A}}'}])
    updated = call(service, 'noteTypes.update', noteType={'id': model['id']},
                   patch={'name': 'Renamed Type', 'css': '.card { color: red; }', 'sortField': 'A',
                          'latexHeader': 'header', 'latexFooter': 'footer', 'latexSvg': True})
    assert (updated['name'], updated['sortField'], updated['latexSvg']) == ('Renamed Type', 'A', True)
    native_model = service.col.models.get(int(model['id']))
    assert native_model['sortf'] == 1 and native_model['latexPre'] == 'header'
    assert native_model['latexPost'] == 'footer'
    created = call(service, 'notes.create', noteType={'id': model['id']}, deck={'name': 'Default'},
                   fields={'Q': 'question', 'A': 'response'})
    rendered = call(service, 'cards.render', id=created['cardIds'][0])
    assert 'question' in rendered['questionHtml'] and 'response' in rendered['answerHtml']
    assert rendered['css'] == updated['css']


def test_v1_integrity_stats_and_latest_review(native):
    owner, service = native
    assert call(service, 'collection.get')['session'] == 'test-session'
    assert call(service, 'reviews.getLatestId')['id'] is None
    created = call(service, 'notes.create', **note_input('stats'))
    card = created['cardIds'][0]
    prediction = call(service, 'scheduling.predict', cardId=card)
    answer = call(service, 'scheduling.answer', cardId=card, rating='good', stateToken=prediction['stateToken'])
    assert call(service, 'reviews.getLatestId', cardIds=[card])['id'] == answer['reviewId']
    selected = service.col.decks.selected()
    report = call(service, 'statistics.getHtml', deck={'name': 'Default'})
    assert report['format'] == 'legacyReport' and '<' in report['html']
    assert service.col.decks.selected() == selected
    assert call(service, 'statistics.getToday')['count'] >= 1
    assert call(service, 'statistics.getSummary')['noteCount'] == 1
    assert call(service, 'collection.checkIntegrity')['problems'] == []
    assert service.col.note_count() == 1


def test_statistics_get_today_day_number_matches_cards_get_due_day(native):
    owner, service = native
    created = call(service, 'notes.create', **note_input('day number'))
    card = created['cardIds'][0]
    day_number = call(service, 'statistics.getToday')['dayNumber']
    call(service, 'scheduling.setDueDate', cardIds=[card], days='0')
    assert call(service, 'cards.get', id=card)['scheduling']['due']['day'] == day_number
    call(service, 'scheduling.setDueDate', cardIds=[card], days='3')
    assert call(service, 'cards.get', id=card)['scheduling']['due']['day'] == day_number + 3


def test_statistics_summaries_follow_native_review_kinds(native):
    """Native summaries from 2.1.56 and the raw-row port before it agree on the same history."""
    owner, service = native
    cards = [call(service, 'notes.create', **note_input(front))['cardIds'][0] for front in ('a', 'b', 'c')]
    prediction = call(service, 'scheduling.predict', cardId=cards[0])
    call(service, 'scheduling.answer', cardId=cards[0], rating='good', stateToken=prediction['stateToken'])
    service.col.sched.suspend_cards([int(cards[1])])
    cutoff = compat.day_cutoff(service.col)
    # A mature review yesterday and a manual entry today, which summaries ignore.
    for stamp, kind in (((cutoff - 86400 - 10) * 1000, 1), ((cutoff - 60) * 1000, 4)):
        service.col.db.execute('insert into revlog values (?, ?, -1, 3, 40, 30, 2500, 5000, ?)',
                               stamp, int(cards[2]), kind)
    assert call(service, 'statistics.getToday')['count'] == 1
    days = {entry['day']: entry['count'] for entry in call(service, 'statistics.getReviewDays')}
    today = call(service, 'statistics.getToday')['day']
    yesterday = (datetime.datetime.strptime(today, '%Y-%m-%d').date() - datetime.timedelta(days=1)).isoformat()
    assert days == {today: 1, yesterday: 1}
    summary = call(service, 'statistics.getSummary')
    assert (summary['reviewCount'], summary['newCount'], summary['learningCount'], summary['suspendedCount']) == (2, 1, 1, 1)

@pytest.mark.parametrize('filename,expected', [
    ('simple.txt', 'simple.txt'),
    ('cafe\u0301.txt', 'caf\u00e9.txt'),
    ('a[]<>:"?*^|\r\nb.txt', 'ab.txt'),
    ('space and_\U0001f600.txt', 'space and_\U0001f600.txt'),
])
@pytest.mark.parametrize('api', ['v1', 'legacy'])
def test_media_filename_native_round_trip(admitted, api, filename, expected):
    owner, service, drain, work, notifications = admitted
    data = base64.b64encode(b'filename compatibility').decode()
    assert service.media_filename(filename) == expected
    if api == 'v1':
        response = owner.runtime.dispatcher.request({
            'jsonrpc': '2.0', 'id': 1, 'method': 'media.store',
            'params': {'filename': filename, 'source': {'data': data}}})
        drain()
        record = owner.runtime.operations.get(response.value['result']['operationId'])
        assert record['state'] == 'succeeded'
        actual = record['result']['filename']
    else:
        actual = old((owner, service), 'storeMediaFile', filename=filename, data=data)
    assert actual == expected
    path = Path(service.col.media.dir()) / actual
    assert path.read_bytes() == b'filename compatibility'
    if api == 'v1':
        assert call(service, 'media.get', filename=filename)['data'] == data
        assert call(service, 'media.delete', filename=filename) == {'changed': True}
    else:
        assert old((owner, service), 'retrieveMediaFile', filename=filename) == data
        old((owner, service), 'deleteMediaFile', filename=filename)
    assert not path.exists()


@pytest.mark.parametrize('filename', ['.', '..', '../escape.txt', 'dir/file.txt',
                                     'dir\\file.txt', 'escape\0.txt', '/absolute.txt'])
def test_media_filename_rejects_paths(native, filename):
    owner, service = native
    with pytest.raises(ApiError) as caught:
        service.store_bytes(filename, b'outside the media directory')
    assert caught.value.kind == 'invalidParams'


def test_v1_media_storage_completion_and_native_files(admitted, tmp_path):
    owner, service, drain, work, notifications = admitted
    def request(method, params):
        response = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        drain()
        return response.value
    source = tmp_path / 'incoming'
    source.write_bytes(b'first')
    response = request('media.store', {'filename': 'compatibility.txt', 'source': {'path': str(source)}})
    handle = response['result']['operationId']
    record = request('operations.get', {'operationId': handle})['result']
    assert record['state'] == 'succeeded' and record['result']['filename'] == 'compatibility.txt'
    assert call(service, 'media.get', filename='compatibility.txt')['data'] == base64.b64encode(b'first').decode()
    assert call(service, 'media.list', pattern='compatibility*') == ['compatibility.txt']
    assert Path(call(service, 'media.getDirectory')['path']) == Path(service.col.media.dir()).resolve()
    response = request('media.store', {'filename': 'compatibility.txt', 'collision': 'replace',
                                     'source': {'data': base64.b64encode(b'replaced').decode()}})
    record = request('operations.get', {'operationId': response['result']['operationId']})['result']
    assert record['state'] == 'succeeded'
    assert (Path(service.col.media.dir()) / 'compatibility.txt').read_bytes() == b'replaced'
    response = request('media.store', {'filename': 'compatibility.txt', 'collision': 'error', 'source': {'path': str(source)}})
    record = request('operations.get', {'operationId': response['result']['operationId']})['result']
    assert record['state'] == 'failed' and record['error']['data']['type'] == 'conflict'
    assert call(service, 'media.delete', filename='compatibility.txt') == {'changed': True}
    assert call(service, 'media.list', pattern='compatibility*') == []
    with pytest.raises(ApiError):
        call(service, 'media.get', filename='compatibility.txt')


def test_discovery_permissions_and_operation_endpoints(admitted, monkeypatch):
    from plugin import util
    owner, service, drain, work, notifications = admitted
    monkeypatch.setattr(util, 'setting', lambda key: util.DEFAULT_CONFIG[key])
    description = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': 'api.describe'}).value['result']
    unavailable = {method['name']: method['reason'] for method in description['methods'] if not method['available']}
    assert description['ankiVersion'] and all(unavailable.values())
    if compat.at_least(23, 10):
        # Every native interface exists from 23.10; gating there would be a regression.
        assert not unavailable
    permission = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': 'access.requestPermission'},
                                                  {'origin': 'http://localhost', 'allowed': True}).value['result']
    assert permission == {'permission': 'granted', 'requireApiKey': False}
    assert old((owner, service), 'requestPermission', origin='http://localhost', allowed=True)['permission'] == 'granted'
    response = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': 'api.execute',
                                                'params': {'commands': [{'method': 'decks.create', 'params': {'name': 'Cancelled'}}]}})
    id = response.value['result']['operationId']
    cancelled = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 2, 'method': 'operations.cancel',
                                                 'params': {'operationId': id}}).value['result']
    assert cancelled == {'requested': True}
    drain()
    status = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 3, 'method': 'operations.get',
                                              'params': {'operationId': id}}).value['result']
    assert status['state'] == 'cancelled' and service.col.decks.by_name('Cancelled') is None


def test_legacy_note_validation_updates_tags_and_deletion(native):
    owner, service = native
    sources = [legacy_note('first'), legacy_note('second')]
    assert old(native, 'canAddNotes', notes=sources) == [True, True]
    assert old(native, 'canAddNotesWithErrorDetail', notes=sources) == [{'canAdd': True}, {'canAdd': True}]
    assert old(native, 'canAddNoteWithErrorDetail', note=sources[0]) == {'canAdd': True}
    ids = old(native, 'addNotes', notes=sources)
    assert len(ids) == 2 and all(isinstance(id, int) for id in ids)
    assert not old(native, 'canAddNoteWithErrorDetail', note=sources[0])['canAdd']
    old(native, 'updateNoteFields', note={'id': ids[0], 'fields': {'Back': 'changed'}})
    old(native, 'updateNote', note={'id': ids[1], 'fields': {'Back': 'changed too'}, 'tags': ['initial']})
    old(native, 'updateNoteTags', note=ids[0], tags=['start'])
    assert service.col.get_note(ids[0])['Back'] == 'changed'
    assert service.col.get_note(ids[1])['Back'] == 'changed too'
    old(native, 'addTags', notes=ids, tags='added extra')
    assert set(old(native, 'getNoteTags', note=ids[0])) == {'start', 'added', 'extra'}
    old(native, 'removeTags', notes=ids, tags='extra')
    old(native, 'replaceTags', notes=[ids[0]], tag_to_replace='added', replace_with_tag='renamed')
    old(native, 'replaceTagsInAllNotes', tag_to_replace='renamed', replace_with_tag='final')
    assert set(old(native, 'getNoteTags', note=ids[0])) == {'start', 'final'}
    assert 'final' in old(native, 'getTags')
    assert old(native, 'findNotes', query='tag:final') == [ids[0]]
    assert old(native, 'findNotes') == []
    assert old(native, 'notesModTime', notes=ids)[0]['mod'] == service.col.get_note(ids[0]).mod
    old(native, 'deleteNotes', notes=[*ids, 999])
    old(native, 'clearUnusedTags')
    assert service.col.note_count() == 0 and old(native, 'getTags') == []
    # Obsidian-Anki-Sync calls this after every sync; it no longer deletes note types.
    unused = len(service.col.models.all_names_and_ids())
    assert old(native, 'removeEmptyNotes') is None
    assert len(service.col.models.all_names_and_ids()) == unused


def test_legacy_decks_configs_and_card_projections(native):
    owner, service = native
    id = old(native, 'addNote', note=legacy_note('decks'))
    card = service.col.get_note(id).card_ids()[0]
    did = old(native, 'createDeck', deck='Destination')
    assert old(native, 'deckNameFromId', deckId=did) == 'Destination'
    assert old(native, 'deckNamesAndIds')['Destination'] == did
    old(native, 'changeDeck', cards=[card], deck='Destination')
    assert old(native, 'getDecks', cards=[card]) == {'Destination': [card]}
    assert old(native, 'getDeckStats', decks=['Destination'])[str(did)]['total_in_deck'] == 1
    child = old(native, 'createDeck', deck='Destination::Child')
    old(native, 'addNote', note={**legacy_note('child'), 'deckName': 'Destination::Child'})
    stats = old(native, 'getDeckStats', decks=['destination', 'Destination::Child'])
    # Upstream reported native tree nodes: leaf names and each deck's own cards.
    assert list(stats) == [str(did), str(child)]
    assert stats[str(did)]['name'] == 'Destination' and stats[str(did)]['total_in_deck'] == 1
    assert stats[str(did)]['new_count'] == 2
    assert stats[str(child)]['name'] == 'Child' and stats[str(child)]['total_in_deck'] == 1
    assert old(native, 'cardsToNotes', cards=[card, card, 999]) == [id]
    assert old(native, 'cardsModTime', cards=[card])[0]['mod'] == service.col.get_card(card).mod
    config = old(native, 'cloneDeckConfigId', name='Clone')
    assert old(native, 'setDeckConfigId', decks=['Destination'], configId=config)
    assert old(native, 'getDeckConfig', deck='Destination')['id'] == config
    assert old(native, 'removeDeckConfigId', configId=config)
    assert old(native, 'getDeckConfig', deck='Destination')['id'] == 1
    old(native, 'deleteDecks', decks=['Destination'], cardsToo=True)
    assert service.col.decks.by_name('Destination') is None and service.col.note_count() == 0


def test_filtered_build_order_is_not_reported_as_timestamp(native):
    owner, service = native
    col = service.col
    if hasattr(col, 'schedVer') and col.schedVer() == 1:
        # The v1 scheduler leaves learning cards out of filtered decks.
        if hasattr(col, 'upgrade_to_v2_scheduler'):
            col.upgrade_to_v2_scheduler()
        else:
            col.changeSchedulerVer(2)
    learning, review = (col.get_note(old(native, 'addNote', note=legacy_note(front))).card_ids()[0]
                        for front in ('learning', 'review'))
    old(native, 'answerCards', answers=[{'cardId': learning, 'ease': 1}, {'cardId': review, 'ease': 4}])
    home_due = col.get_card(learning).due
    did = col.decks.new_filtered('Filtered')
    deck = col.decks.get(did)
    deck['terms'] = [['cid:{}'.format(learning), 100, 0], ['cid:{}'.format(review), 100, 0]]
    col.decks.save(deck)
    col.sched.rebuild_filtered_deck(did)
    # Native filtered builds keep the learning queue but replace due with a negative build order.
    native_card = col.get_card(learning)
    assert (native_card.queue, native_card.odid, native_card.odue) == (1, 1, home_due) and native_card.due < 0
    records = {item['result']['id']: item['result']
               for item in call(service, 'cards.getMany', ids=[str(learning), str(review)])['items']}
    assert records[str(learning)]['scheduling']['queue'] == 'learning'
    assert sorted((value['scheduling']['due']['kind'], value['scheduling']['due'].get('position'))
                  for value in records.values()) == [('position', 0), ('position', 1)]
    assert old(native, 'getDecks', cards=[learning, review]) == {'Filtered': [learning, review]}
    col.sched.empty_filtered_deck(did)
    due = call(service, 'cards.get', id=str(learning))['scheduling']['due']
    assert due == {'kind': 'timestamp', 'at': timestamp(home_due)}
    # Windows rejects negative fromtimestamp() input, so pre-1970 values must not depend on it.
    assert timestamp(-100000) == '1969-12-30T20:13:20.000Z'


def test_legacy_scheduling_metadata_and_reviews(native):
    owner, service = native
    id = old(native, 'addNote', note=legacy_note('schedule'))
    card = service.col.get_note(id).card_ids()[0]
    assert old(native, 'areDue', cards=[card]) == [True]
    assert old(native, 'getIntervals', cards=[card]) == [0]
    assert old(native, 'suspend', cards=[card])
    assert old(native, 'areDue', cards=[card]) == [False]
    assert old(native, 'suspended', card=card)
    assert old(native, 'areSuspended', cards=[card, 999]) == [True, None]
    assert old(native, 'unsuspend', cards=[card]) is None
    assert not old(native, 'suspended', card=card)
    service.col.db.execute('update cards set queue = -3 where id = ?', card)
    assert old(native, 'areDue', cards=[card]) == [False]
    service.col.db.execute('update cards set queue = 0 where id = ?', card)
    assert old(native, 'areDue', cards=[card]) == [True]
    assert old(native, 'setEaseFactors', cards=[card], easeFactors=[2400]) == [True]
    assert old(native, 'getEaseFactors', cards=[card]) == [2400]
    assert old(native, 'setSpecificValueOfCard', card=card, keys=['flags'], newValues=[4]) == [True]
    assert service.col.get_card(card).flags & 7 == 4
    # Historical scripts reorder new cards by writing the due position directly.
    assert old(native, 'setSpecificValueOfCard', card=card, keys=['due'], newValues=[42]) == [True]
    assert service.col.get_card(card).due == 42
    assert old(native, 'answerCards', answers=[{'cardId': card, 'ease': 3}, {'cardId': 999, 'ease': 3}]) == [True, False]
    assert old(native, 'getReviewsOfCards', cards=[card])[str(card)]
    rows = old(native, 'cardReviews', deck='Default', startID=0)
    assert len(rows) == 1 and rows[0][1] == card
    assert old(native, 'getLatestReviewID', deck='Default') == rows[0][0]
    assert len(old(native, 'getIntervals', cards=[card], complete=True)[0]) == 1
    old(native, 'setDueDate', cards=[card], days='0')
    assert service.col.get_card(card).queue == 2
    due = service.col.get_card(card).due
    with pytest.raises(ApiError) as caught:
        old(native, 'setSpecificValueOfCard', card=card, keys=['due'], newValues=[42])
    assert caught.value.kind == 'compatibilityError' and service.col.get_card(card).due == due
    lapses = service.col.get_card(card).lapses
    reviews = set(service.col.db.list('select id from revlog where cid=?', card))
    old(native, 'relearnCards', cards=[card])
    assert service.col.get_card(card).lapses == lapses + 1
    added = set(service.col.db.list('select id from revlog where cid=?', card)) - reviews
    assert len(added) == 1
    assert service.col.db.scalar('select ease from revlog where id=?', added.pop()) == 1
    old(native, 'forgetCards', cards=[card])
    assert service.col.get_card(card).type == 0
    historical_id = int(time.time() * 1000) - 86400000
    old(native, 'insertReviews', reviews=[[historical_id, card, 0, 3, 4, -60, 2500, 500, 1]])
    stored = old(native, 'getReviewsOfCards', cards=[card])[str(card)]
    assert next(row for row in stored if row['id'] == historical_id)['lastIvl'] == -60
    assert service.col.db.scalar('select usn from revlog where id=?', historical_id) == -1
    assert old(native, 'getNumCardsReviewedToday') >= 1
    assert old(native, 'getNumCardsReviewedByDay')
    assert '<' in old(native, 'getCollectionStatsHTML')


def card_columns(col, id):
    card = col.get_card(id)
    return (card.did, card.due, card.odue, card.odid, card.factor, card.ivl, card.reps, card.lapses,
            card.flags, card.queue, card.type, card.left, getattr(card, 'custom_data', None))


@pytest.mark.parametrize('params,expected', [
    ({'card': ['CARD'], 'keys': ['factor'], 'newValues': [2000]}, False),
    ({'card': 'abc', 'keys': ['factor'], 'newValues': [2000]}, False),
    ({'keys': ['factor', 'reps'], 'newValues': [2000]}, False),
    # Protected keys need warning_check, including the historical README sample.
    ({'keys': ['ivl'], 'newValues': [5]}, False),
    ({'keys': ['did'], 'newValues': [1]}, False),
    ({'keys': ['flags', 'odue'], 'newValues': ['1', '-100']}, False),
    ({'keys': ['factor', 'factor'], 'newValues': [2000, 2100]}, 'compatibilityError'),
    ({'keys': ['data'], 'newValues': ['x']}, 'compatibilityError'),
    ({'keys': ['missing'], 'newValues': [1]}, 'compatibilityError'),
    ({'keys': ['flags', 'factor'], 'newValues': [1, 2000]}, 'compatibilityError'),
    ({'keys': ['due', 'factor'], 'newValues': [5, 2000]}, 'compatibilityError'),
    ({'keys': ['did', 'flags'], 'newValues': [1, 1], 'warning_check': True}, 'compatibilityError'),
] + [({'keys': [key], 'newValues': [value], 'warning_check': True}, 'compatibilityError')
     for key, value in (('queue', 2), ('type', 2), ('odue', -100), ('odid', 1), ('left', 1), ('mod', 1),
                        ('usn', 1), ('id', 1), ('nid', 1), ('ord', 1))])
def test_legacy_specific_value_rejections_leave_card_unchanged(native, params, expected):
    owner, service = native
    card = service.col.get_note(old(native, 'addNote', note=legacy_note('reject'))).card_ids()[0]
    before = card_columns(service.col, card)
    params = {'card': card, **params}
    if params['card'] == ['CARD']:
        params['card'] = [card]
    if expected is False:
        assert old(native, 'setSpecificValueOfCard', **params) is False
    else:
        with pytest.raises(ApiError) as caught:
            old(native, 'setSpecificValueOfCard', **params)
        assert caught.value.kind == expected
    assert card_columns(service.col, card) == before


@pytest.mark.parametrize('key,value,message', [
    ('factor', 1000, 'SM-2 ease'),
    ('flags', 8, None),
    ('flags', '1', None),
    ('did', 999, 'not found'),
    ('did', 'FILTERED', None),
    ('due', -1, None),
    ('due', 'first', None),
    ('custom_data', '[1]', None),
])
def test_legacy_specific_value_native_failures_leave_card_unchanged(native, key, value, message):
    owner, service = native
    col = service.col
    card = col.get_note(old(native, 'addNote', note=legacy_note('fail'))).card_ids()[0]
    if value == 'FILTERED':
        value = col.decks.new_filtered('Filtered')
    before = card_columns(col, card)
    result = old(native, 'setSpecificValueOfCard', card=card, keys=[key], newValues=[value], warning_check=True)
    assert len(result) == 1 and result[0][0] is False and isinstance(result[0][1], str)
    if message:
        assert message in result[0][1]
    assert card_columns(col, card) == before


def test_legacy_specific_value_writes_supported_card_values(native):
    owner, service = native
    col = service.col
    def specific(card, keys, values, **extra):
        return old(native, 'setSpecificValueOfCard', card=card, keys=keys, newValues=values, **extra)
    card = col.get_note(old(native, 'addNote', note=legacy_note('values'))).card_ids()[0]
    other = col.get_note(old(native, 'addNote', note=legacy_note('other'))).card_ids()[0]
    untouched = card_columns(col, other)
    assert specific(card, ['factor'], [2100]) == [True]
    assert col.get_card(card).factor == 2100
    # The compatibility boundary accepts string IDs, scalar keys/values and string warning_check.
    assert old(native, 'setSpecificValueOfCard', card=str(card), keys='factor', newValues=2150) == [True]
    assert col.get_card(card).factor == 2150
    assert specific(card, ['ivl'], [3], warning_check='true') == [True]
    assert col.get_card(card).ivl == 3
    assert specific(card, ['factor', 'ivl', 'reps', 'lapses'], [2200, 7, 3, 1], warning_check=True) == [True]
    stored = col.get_card(card)
    assert (stored.factor, stored.ivl, stored.reps, stored.lapses) == (2200, 7, 3, 1)
    for flag in (7, 0):
        assert specific(card, ['flags'], [flag]) == [True]
        assert col.get_card(card).flags & 7 == flag
    target = col.decks.id('Target')
    assert specific(card, ['did'], [target], warning_check=True) == [True]
    assert col.get_card(card).did == target
    if hasattr(col.get_card(card), 'custom_data'):
        assert specific(card, ['custom_data'], ['{"source":"script"}']) == [True]
        assert json.loads(col.get_card(card).custom_data) == {'source': 'script'}
    else:
        assert specific(card, ['custom_data'], ['{}']) == [[False, 'Card custom data requires Anki 2.1.55.']]
    assert card_columns(col, other) == untouched


def test_legacy_specific_value_due_sets_only_the_given_new_card_position(native):
    owner, service = native
    col = service.col
    def specific(card, value):
        return old(native, 'setSpecificValueOfCard', card=card, keys=['due'], newValues=[value])
    note = old(native, 'addNote', note={**legacy_note('pair'), 'modelName': 'Basic (and reversed card)'})
    forward, reverse = sorted(col.get_note(note).card_ids(), key=lambda id: col.get_card(id).ord)
    later = col.get_note(old(native, 'addNote', note=legacy_note('later'))).card_ids()[0]
    positions = {id: col.get_card(id).due for id in (forward, later)}
    # Like the historical raw write, siblings and cards already at the position stay put.
    assert specific(reverse, positions[later]) == [True]
    assert col.get_card(reverse).due == positions[later]
    assert {id: col.get_card(id).due for id in (forward, later)} == positions
    assert specific(reverse, 0) == [True]
    assert (col.get_card(reverse).due, col.get_card(reverse).queue, col.get_card(reverse).type) == (0, 0, 0)
    # Browser reposition options belong to the user, not to this single-card write.
    try:
        from anki.collection import Config
    except ImportError:
        Config = None  # Releases before 2.1.45 have no remembered reposition options.
    options = [getattr(Config.Bool, name) for name in ('RANDOM_ORDER_REPOSITION', 'SHIFT_POSITION_OF_EXISTING_CARDS')
               if Config and hasattr(Config.Bool, name)]
    for option in options:
        col.set_config_bool(option, True)
    assert specific(reverse, 3) == [True]
    assert col.get_card(reverse).due == 3 and all(col.get_config_bool(option) for option in options)
    # Suspended and buried new cards keep their position and queue.
    old(native, 'suspend', cards=[later])
    assert specific(later, 7) == [True]
    assert (col.get_card(later).due, col.get_card(later).queue) == (7, -1)
    col.db.execute('update cards set queue = -3 where id = ?', reverse)
    assert specific(reverse, 8) == [True]
    assert (col.get_card(reverse).due, col.get_card(reverse).queue) == (8, -3)
    # Filtered and learning cards store other due meanings and are refused.
    did = col.decks.new_filtered('Filtered')
    deck = col.decks.get(did)
    deck['terms'] = [['cid:{}'.format(forward), 100, 0]]
    col.decks.save(deck)
    col.sched.rebuild_filtered_deck(did)
    learning = col.get_note(old(native, 'addNote', note=legacy_note('learning'))).card_ids()[0]
    old(native, 'answerCards', answers=[{'cardId': learning, 'ease': 1}])
    assert col.get_card(forward).did == did and col.get_card(learning).queue == 1
    for card in (forward, learning):
        before = card_columns(col, card)
        with pytest.raises(ApiError) as caught:
            specific(card, 5)
        assert caught.value.kind == 'compatibilityError'
        assert card_columns(col, card) == before


@pytest.mark.parametrize('keys,values', [(['due'], [5]), (['factor'], [2100])])
def test_legacy_specific_value_card_writes_notify_the_gui(admitted, keys, values):
    owner, service, drain, _, notifications = admitted
    card = service.col.get_note(old((owner, service), 'addNote', note=legacy_note('notify'))).card_ids()[0]
    service.changes.clear()
    pending = owner.handler_async({'action': 'setSpecificValueOfCard', 'version': 6,
                                   'params': {'card': card, 'keys': keys, 'newValues': values}})
    drain()
    assert pending.value == {'result': [True], 'error': None}
    # Anki 2.1.45's update_card drops the backend's changes, which must still refresh the GUI.
    assert notifications


def test_legacy_card_batches_skip_missing_and_unanswerable_cards(native):
    owner, service = native
    old(native, 'createDeck', deck='Target')
    cards = [service.col.get_note(old(native, 'addNote', note=legacy_note(front))).card_ids()[0]
             for front in ('one', 'two', 'three')]
    # Historical bulk writes ignored missing IDs instead of failing after writing.
    assert old(native, 'changeDeck', cards=[cards[0], 999], deck='Target') is None
    assert service.col.decks.name(service.col.get_card(cards[0]).did) == 'Target'
    assert old(native, 'setDueDate', cards=[999, cards[1]], days='1') is True
    assert service.col.get_card(cards[1]).queue == 2
    with pytest.raises(ApiError, match='^soon$'):
        old(native, 'setDueDate', cards=[cards[1]], days='soon')
    assert old(native, 'forgetCards', cards=[cards[1], 999]) is None
    assert service.col.get_card(cards[1]).type == 0
    # One unanswerable card fails individually without aborting the batch.
    old(native, 'suspend', cards=[cards[1]])
    answers = [{'cardId': id, 'ease': 3} for id in cards]
    assert old(native, 'answerCards', answers=answers) == [True, False, True]
    assert [service.col.get_card(id).reps for id in cards] == [1, 0, 1]
    # The card shown in the reviewer is left for the reviewer to answer.
    owner.runtime.active_reviewer_card = cards[2]
    assert old(native, 'answerCards', answers=[answers[0], answers[2]]) == [True, False]
    assert [service.col.get_card(id).reps for id in cards] == [2, 0, 1]
    owner.runtime.active_reviewer_card = None
    # Invalid input is rejected before any card is answered.
    with pytest.raises(ApiError, match='Invalid ease'):
        old(native, 'answerCards', answers=[{'cardId': cards[0], 'ease': 3}, {'cardId': cards[2], 'ease': 5}])
    assert [service.col.get_card(id).reps for id in cards] == [2, 0, 1]


def test_legacy_media_and_packages(native, tmp_path):
    owner, service = native
    data = base64.b64encode(b'original').decode()
    assert old(native, 'storeMediaFile', filename='legacy.txt', data=data) == 'legacy.txt'
    assert old(native, 'retrieveMediaFile', filename='legacy.txt') == data
    assert old(native, 'getMediaFilesNames', pattern='legacy*') == ['legacy.txt']
    assert Path(old(native, 'getMediaDirPath')) == Path(service.col.media.dir()).resolve()
    assert old(native, 'storeMediaFile', filename='skip.txt', data=data,
               skipHash=hashlib.md5(b'original').hexdigest()) is None
    assert not (Path(service.col.media.dir()) / 'skip.txt').exists()
    old(native, 'deleteMediaFile', filename='legacy.txt')
    old(native, 'deleteMediaFile', filename='legacy.txt')
    assert old(native, 'retrieveMediaFile', filename='legacy.txt') is False
    id = old(native, 'addNote', note=legacy_note('package round trip'))
    path = str(tmp_path / 'legacy.apkg')
    assert old(native, 'exportPackage', deck='Default', path=path)
    assert Path(path).stat().st_size > 0
    old(native, 'deleteNotes', notes=[id])
    assert old(native, 'importPackage', path=path)
    assert service.col.note_count() == 1
    assert service.col.get_note(service.col.find_notes('')[0])['Front'] == 'package round trip'


def test_legacy_note_type_structure_and_conversion(native):
    owner, service = native
    model = old(native, 'createModel', modelName='Legacy Type', inOrderFields=['Front', 'Back'],
                cardTemplates=[{'Name': 'One', 'Front': '{{Front}}', 'Back': '{{Back}}'}], css='old css')
    assert 'Legacy Type' in old(native, 'modelNames')
    assert old(native, 'modelNamesAndIds')['Legacy Type'] == model['id']
    assert old(native, 'modelNameFromId', modelId=model['id']) == 'Legacy Type'
    assert old(native, 'findModelsById', modelIds=[model['id']])[0]['name'] == 'Legacy Type'
    assert old(native, 'findModelsByName', modelNames=['Legacy Type'])[0]['id'] == model['id']
    defaults = service.col.models.new('defaults')
    assert (model['latexPre'], model['latexPost']) == (defaults['latexPre'], defaults['latexPost']) != ('', '')
    assert old(native, 'modelFieldNames', modelName='Legacy Type') == ['Front', 'Back']
    old(native, 'modelFieldAdd', modelName='Legacy Type', fieldName='Extra', index=1)
    old(native, 'modelFieldSetFont', modelName='Legacy Type', fieldName='Extra', font='Arial')
    old(native, 'modelFieldSetFontSize', modelName='Legacy Type', fieldName='Extra', fontSize=24)
    assert old(native, 'modelFieldSetDescription', modelName='Legacy Type', fieldName='Extra', description='description')
    assert old(native, 'modelFieldFonts', modelName='Legacy Type')['Extra'] == {'font': 'Arial', 'size': 24}
    assert old(native, 'modelFieldDescriptions', modelName='Legacy Type')[1] == 'description'
    old(native, 'modelFieldRename', modelName='Legacy Type', oldFieldName='Extra', newFieldName='Renamed')
    old(native, 'modelFieldReposition', modelName='Legacy Type', fieldName='Renamed', index=0)
    old(native, 'modelFieldReposition', modelName='Legacy Type', fieldName='Renamed', index=9)
    assert old(native, 'modelFieldNames', modelName='Legacy Type') == ['Front', 'Back', 'Renamed']
    old(native, 'modelFieldAdd', modelName='Legacy Type', fieldName='Late', index=99)
    assert old(native, 'modelFieldNames', modelName='Legacy Type')[-1] == 'Late'
    old(native, 'modelFieldRemove', modelName='Legacy Type', fieldName='Late')
    old(native, 'modelFieldRemove', modelName='Legacy Type', fieldName='Renamed')
    old(native, 'modelTemplateAdd', modelName='Legacy Type', template={'Name': 'Two', 'Front': '{{Back}}', 'Back': '{{Front}}'})
    old(native, 'modelTemplateRename', modelName='Legacy Type', oldTemplateName='Two', newTemplateName='Renamed')
    old(native, 'modelTemplateReposition', modelName='Legacy Type', templateName='Renamed', index=0)
    assert list(old(native, 'modelTemplates', modelName='Legacy Type')) == ['Renamed', 'One']
    old(native, 'modelTemplateReposition', modelName='Legacy Type', templateName='Renamed', index=5)
    assert list(old(native, 'modelTemplates', modelName='Legacy Type')) == ['One', 'Renamed']
    old(native, 'modelTemplateRemove', modelName='Legacy Type', templateName='Renamed')
    old(native, 'updateModelTemplates', model={'name': 'Legacy Type', 'templates': {'One': {'Front': '{{Front}} changed'}}})
    assert 'changed' in old(native, 'modelTemplates', modelName='Legacy Type')['One']['Front']
    old(native, 'updateModelStyling', model={'name': 'Legacy Type', 'css': 'new css'})
    assert old(native, 'modelStyling', modelName='Legacy Type') == {'css': 'new css'}
    assert old(native, 'modelFieldsOnTemplates', modelName='Legacy Type') == {'One': [['Front'], ['Back']]}
    assert old(native, 'findAndReplaceInModels', modelName='Legacy Type', findText='changed', replaceText='replaced') == 1
    assert 'replaced' in old(native, 'modelTemplates', modelName='Legacy Type')['One']['Front']
    assert old(native, 'findAndReplaceInModels', modelName='Legacy Type', findText='replaced', replaceText='x',
               front=False, back=False, css=False) == 0
    # Adding a template under an existing name replaces that template's sides.
    old(native, 'modelTemplateAdd', modelName='Legacy Type', template={'Name': 'One', 'Front': '{{Back}} again', 'Back': '{{Front}}'})
    assert old(native, 'modelTemplates', modelName='Legacy Type') == {'One': {'Front': '{{Back}} again', 'Back': '{{Front}}'}}
    id = old(native, 'addNote', note={**legacy_note('conversion'), 'tags': ['old']})
    old(native, 'updateNoteModel', note={'id': id, 'modelName': 'Legacy Type', 'fields': {'Front': 'converted', 'Back': 'answer'}})
    converted = service.col.get_note(id)
    assert converted.mid == model['id'] and converted['Front'] == 'converted'
    # Historical conversion replaced tags, so omitting them clears tags.
    assert converted.tags == []


def test_sync_native_interfaces_without_credentials(native):
    """Offline dependency checks for collection.sync and legacy sync, not a completed sync."""
    owner, service = native
    col = service.col
    if not compat.has(col, '_backend.sync_collection'):
        # Before 2.1.28 Python synced over HTTP itself.
        assert service.runtime.capability_reason('collection.sync', col) == 'Requires the native sync of Anki 2.1.28 or later.'
        return
    from anki.sync import SyncAuth, SyncOutput
    # Bind the exact call shapes used by Gui.collection_sync without making
    # network requests or closing the collection for a full upload/download.
    auth = SyncAuth()
    output = SyncOutput()
    fields = ['host_number', 'required']
    if compat.collection_syncs_media(col):
        for include_media in (False, True):
            inspect.signature(col.sync_collection).bind(auth, include_media)
        for upload in (False, True):
            for server_usn in (None, 0):
                inspect.signature(col.full_upload_or_download).bind(
                    auth=auth, server_usn=server_usn, upload=upload)
        fields += ['new_endpoint', 'server_media_usn']
    else:
        # Before 23.10 media syncs separately and Python holds a write transaction.
        inspect.signature(col.sync_collection).bind(auth)
        inspect.signature(col.full_upload).bind(auth)
        inspect.signature(col.full_download).bind(auth)
        inspect.signature(col.save).bind(trx=False)
        import aqt.mediasync
        assert callable(aqt.mediasync.MediaSyncer.start) and callable(aqt.mediasync.MediaSyncer.is_syncing)
        begin = compat.release_sync_lock(col)
        begin()
        assert col.db.scalar('select count() from col') == 1
    inspect.signature(col.close_for_full_sync).bind()
    inspect.signature(col._load_scheduler).bind()
    for field in fields:
        assert field in output.DESCRIPTOR.fields_by_name
    for state in ('NO_CHANGES', 'NORMAL_SYNC', 'FULL_UPLOAD', 'FULL_DOWNLOAD'):
        assert isinstance(getattr(output, state), int)
    import aqt.main
    if hasattr(aqt.main.AnkiQt, '_close_for_full_download'):
        inspect.signature(aqt.main.AnkiQt._close_for_full_download).bind(None)
    elif hasattr(aqt.main.AnkiQt, 'create_backup_now'):
        inspect.signature(aqt.main.AnkiQt.create_backup_now).bind(None)
    reopen = inspect.signature(aqt.main.AnkiQt.reopen).parameters
    assert 'after_full_sync' in reopen or 'after_full_sync' in inspect.signature(col.reopen).parameters
    # These calls enter the real Rust backend and are harmless while idle.
    if compat.collection_syncs_media(col):
        assert not col.media_sync_status().active
    assert col.abort_sync() is None
    assert col.abort_media_sync() is None
    col._load_scheduler()
    assert col.sched is not None


@pytest.mark.parametrize('method', ['notes.search', 'cards.search'])
@pytest.mark.parametrize('direction', ['ascending', 'descending'])
def test_search_uses_native_browser_sort_columns(native, method, direction):
    owner, service = native
    created = [call(service, 'notes.create', **note_input(front))
               for front in ('zebra', 'apple', 'mango')]
    key = 'noteId' if method == 'notes.search' else 'cardIds'
    ids = [note[key] if key == 'noteId' else note[key][0] for note in created]
    expected = [ids[1], ids[2], ids[0]]
    if direction == 'descending':
        expected.reverse()
    sort = {'column': 'noteFld', 'direction': direction}
    if not hasattr(service.col, 'get_browser_column'):
        with pytest.raises(ApiError) as caught:
            call(service, method, query='note:Basic', sort=sort, limit=2)
        assert caught.value.kind == 'unsupportedCapability'
        return
    page = call(service, method, query='note:Basic', sort=sort, limit=2)
    assert page['ids'] == expected[:2]
    assert call(service, method, query='note:Basic', sort=sort, limit=2,
                cursor=page['nextCursor'])['ids'] == expected[2:]
    with pytest.raises(ApiError, match='sort column'):
        call(service, method, query='', sort={'column': 'missingColumn', 'direction': direction})


def test_legacy_model_conversion_maps_lone_template_by_position(native):
    """A lone source template without a namesake keeps its cards, as raw mid assignment did."""
    owner, service = native
    old(native, 'createModel', modelName='Renamed Card', inOrderFields=['Question', 'Answer'],
        cardTemplates=[{'Name': 'Only', 'Front': '{{Question}}', 'Back': '{{Answer}}'}])
    id = old(native, 'addNote', note=legacy_note('keep'))
    card = service.col.get_note(id).card_ids()[0]
    prediction = call(service, 'scheduling.predict', cardId=str(card))
    call(service, 'scheduling.answer', cardId=str(card), rating='good', stateToken=prediction['stateToken'])
    before = service.col.get_card(card)
    old(native, 'updateNoteModel', note={'id': id, 'modelName': 'Renamed Card',
                                         'fields': {'Question': 'kept', 'Answer': 'answer'}})
    note = service.col.get_note(id)
    assert note['Question'] == 'kept' and note.card_ids() == [card]
    after = service.col.get_card(card)
    assert (after.ord, after.reps, after.ivl, after.due) == (0, before.reps, before.ivl, before.due)
    # Several source templates without namesakes stay ambiguous and leave the note untouched.
    both = old(native, 'addNote', note={**legacy_note('both'), 'modelName': 'Basic (and reversed card)'})
    with pytest.raises(ApiError) as caught:
        old(native, 'updateNoteModel', note={'id': both, 'modelName': 'Renamed Card', 'fields': {'Question': 'x'}})
    assert caught.value.kind == 'compatibilityError'
    assert len(service.col.get_note(both).card_ids()) == 2


def test_legacy_empty_tags_creation_and_tag_edits(native):
    # Tag updates through updateNote/updateNoteTags/updateNoteModel: test_legacy_normalization.
    import copy
    owner, service = native
    tags = ['', 'Pharmacy', 'ObsidianAnkiSync', 'replaceblock']
    expected = set(tags) - {''}
    source = {**legacy_note('empty tags'), 'tags': tags, 'options': {'allowDuplicate': True}}
    original = copy.deepcopy(source)
    assert old(native, 'canAddNoteWithErrorDetail', note=source) == {'canAdd': True}
    assert old(native, 'canAddNotes', notes=[source]) == [True]
    ids = [old(native, 'addNote', note=source), *old(native, 'addNotes', notes=[source])]
    assert source == original
    for id in ids:
        assert set(service.col.get_note(id).tags) == expected
    id = ids[0]
    assert old(native, 'addTags', notes=[id], tags=['', 'added']) is None
    assert set(service.col.get_note(id).tags) == expected | {'added'}
    assert old(native, 'removeTags', notes=[id], tags=['', 'added']) is None
    assert set(service.col.get_note(id).tags) == expected
    with pytest.raises(ApiError) as caught:
        call(service, 'notes.create', **note_input('strict v1', tags=['']))
    assert caught.value.kind == 'invalidParams'
    with pytest.raises(ApiError) as caught:
        old(native, 'updateNoteTags', note=id, tags=['', 123])
    assert caught.value.kind == 'invalidParams'
    assert set(service.col.get_note(id).tags) == expected


def test_v2_scheduler_reports_unsupported_scheduling(native):
    """Collections without v3 (optional before 2.1.66, an upgrade prompt later) report it instead of failing."""
    owner, service = native
    col = service.col
    if not hasattr(col, 'set_v3_scheduler'):
        pytest.skip('This Anki release has no v3 scheduler toggle.')
    col.set_v3_scheduler(False)
    if col.v3_scheduler():
        pytest.skip('This Anki release always uses the v3 scheduler.')
    card = call(service, 'notes.create', **note_input('v2'))['cardIds'][0]
    for method, params in (('scheduling.predict', {'cardId': card}), ('scheduling.getQueue', {})):
        with pytest.raises(ApiError) as caught:
            service.execute(method, params)
        assert caught.value.kind == 'unsupportedCapability' and 'v3 scheduler' in str(caught.value)
    assert call(service, 'cards.get', id=card)['scheduling']['queue'] == 'new'


def test_collection_tasks_run_one_at_a_time_on_threaded_task_managers(monkeypatch):
    import concurrent.futures
    import queue
    import threading
    from types import SimpleNamespace
    main, lock, active, order = queue.Queue(), threading.Lock(), [0, 0], []
    def run_in_background(task, on_done):
        # Task managers before 23.10 run every task on a multi-worker pool.
        def work():
            future = concurrent.futures.Future()
            future.set_result(task())
            main.put(lambda: on_done(future))
        threading.Thread(target=work).start()
    monkeypatch.setattr(compat, 'collection_thread_bound', lambda: False)
    mw = SimpleNamespace(taskman=SimpleNamespace(run_in_background=run_in_background))
    def task(index):
        with lock:
            active[0] += 1
            active[1] = max(active)
        time.sleep(0.02)
        with lock:
            active[0] -= 1
        return index
    for index in range(4):
        compat.run_in_background(mw, lambda index=index: task(index), lambda future: order.append(future.result()))
    while len(order) < 4:
        main.get(timeout=5)()
    assert order == [0, 1, 2, 3] and active[1] == 1


def test_collection_notification_hooks_from_background_work_run_on_main_thread(monkeypatch):
    """The 2.1.24-2.1.26 Browser refreshes its sidebar from these hooks with a Qt timer."""
    import threading
    from types import SimpleNamespace
    from anki import hooks
    names = [name for name in compat.MAIN_THREAD_COLLECTION_HOOKS if hasattr(hooks, name)]
    if not names:
        pytest.skip('This Anki release has no collection notification hooks.')
    queued, calls = [], []
    for name in names:
        hook = getattr(hooks, name)
        # Restore the native hook type after the test.
        monkeypatch.setattr(hook, '__class__', type(hook))
    mw = SimpleNamespace(taskman=SimpleNamespace(run_on_main=queued.append))
    compat.deliver_collection_hooks_on_main(mw)
    compat.deliver_collection_hooks_on_main(mw)
    for name in names:
        hook = getattr(hooks, name)
        args = () if name == 'tag_list_did_update' else ({'name': 'item', 'id': 1},)
        subscriber = lambda *received: calls.append((received, threading.current_thread() is threading.main_thread()))
        hook.append(subscriber)
        try:
            worker = threading.Thread(target=hook, args=args)
            worker.start()
            worker.join(timeout=5)
            assert calls == [] and len(queued) == 1
            queued.pop()()
            hook(*args)
            assert calls == [(args, True)] * 2
        finally:
            hook.remove(subscriber)
            calls.clear()


def test_import_page_completion_report_notifies_watchers_after_native_handler(monkeypatch):
    """Anki 23.10-25.7 leave an unfocused import dialog modal after completion."""
    from types import SimpleNamespace
    if compat.missing_feature('importDialog'):
        pytest.skip('This Anki release has no import dialog.')
    import aqt.mediasrv
    monkeypatch.setattr(aqt.mediasrv, 'post_handlers', dict(aqt.mediasrv.post_handlers))
    queued, calls = [], []
    app = SimpleNamespace(activeWindow=lambda: None, activeModalWidget=lambda: None)
    mw = SimpleNamespace(app=app, taskman=SimpleNamespace(run_on_main=queued.append))
    monkeypatch.setattr(aqt, 'mw', mw, raising=False)
    unwatch = compat.watch_import_done(mw, lambda: calls.append('first'))
    compat.watch_import_done(mw, lambda: calls.append('second'))()
    try:
        assert aqt.mediasrv.post_handlers['importDone']() in (b'', None)
        # Anki's own modality update is queued first.
        assert len(queued) == 2 and calls == []
        for task in queued:
            task()
        assert calls == ['first']
    finally:
        unwatch()
    assert compat._import_done_listeners == []


def test_atomic_creation_fallback_is_one_undo_step(native, monkeypatch):
    # Before 23.10 there is no native bulk add; force that path on later releases too.
    owner, service = native
    has = compat.has
    monkeypatch.setattr(compat, 'has', lambda root, path: path != 'add_notes' and has(root, path))
    call(service, 'notes.create', **note_input('kept'))
    call(service, 'notes.createMany', atomic=True, notes=[note_input('first'), note_input('second')])
    assert service.col.note_count() == 3
    call(service, 'collection.undo')
    assert service.col.note_count() == 1
    add_note = service.col.add_note
    def fail_second(note, deck_id):
        if service.col.note_count() > 1:
            raise RuntimeError('add failed')
        return add_note(note, deck_id)
    monkeypatch.setattr(service.col, 'add_note', fail_second)
    with pytest.raises(RuntimeError):
        call(service, 'notes.createMany', atomic=True, notes=[note_input('third'), note_input('fourth')])
    assert service.col.note_count() == 1
    # Undoing the failed batch must not restore its rolled-back note.
    call(service, 'collection.undo')
    assert service.col.note_count() == 1


def test_moving_filtered_cards_returns_them_home_first(native):
    owner, service = native
    col = service.col
    card = int(call(service, 'notes.create', **note_input('filtered move'))['cardIds'][0])
    home_due = col.get_card(card).due
    did = col.decks.new_filtered('Filtered')
    deck = col.decks.get(did)
    deck['terms'] = [['cid:{}'.format(card), 100, 0]]
    col.decks.save(deck)
    col.sched.rebuild_filtered_deck(did)
    assert col.get_card(card).odid
    target = call(service, 'decks.create', name='Destination')
    assert call(service, 'cards.move', ids=[str(card)], deck={'id': target['id']})['items'][0]['result']['changed']
    moved = col.get_card(card)
    assert (moved.did, moved.odid, moved.odue, moved.due) == (int(target['id']), 0, 0, home_due)


def test_adding_tags_a_note_already_has_leaves_it_unchanged(native):
    owner, service = native
    id = int(call(service, 'notes.create', **note_input('tagged', tags=['Present']))['noteId'])
    # An old mod time and a synced usn make any rewrite of the note visible.
    service.col.db.execute('update notes set mod=1, usn=0 where id=?', id)
    assert call(service, 'tags.add', noteIds=[str(id)], tags=['Present', 'present']) == {
        'items': [{'index': 0, 'result': {'changed': False}}]}
    assert old(native, 'addTags', notes=[id], tags='present') is None
    note = service.col.get_note(id)
    assert (note.tags, note.mod, note.usn) == (['Present'], 1, 0)
    assert call(service, 'tags.add', noteIds=[str(id)], tags=['New', 'new'])['items'][0]['result'] == {'changed': True}
    assert service.col.get_note(id).tags == ['New', 'Present']


def test_tags_containing_spaces_are_split_as_anki_stores_them(native):
    owner, service = native
    ids = [call(service, 'notes.create', **note_input(f'spaced {n}'))['noteId'] for n in range(3)]

    def tags(n):
        return service.col.get_note(int(ids[n])).tags

    # Anki saves "a b" as two tags; U+3000 (ideographic space) separates tags too.
    call(service, 'tags.add', noteIds=ids, tags=['a b', 'C\u3000d'])
    # Anki before 2.1.24 sorts stored tags case-sensitively; later releases ignore case.
    assert [sorted(tags(n), key=str.lower) for n in range(3)] == [['a', 'b', 'C', 'd']] * 3
    assert call(service, 'tags.add', noteIds=ids[:1], tags=['B A']) == {
        'items': [{'index': 0, 'result': {'changed': False}}]}
    assert call(service, 'tags.remove', noteIds=ids[:1], tags=['a b', 'C\u3000d']) == {
        'items': [{'index': 0, 'result': {'changed': True}}]}
    assert tags(0) == []
    # tags.replace changes a note only when it has every tag in "from".
    assert call(service, 'tags.replace', allNotes=True, **{'from': 'a z', 'to': 'g'}) == {'changedCount': 0}
    assert call(service, 'tags.replace', allNotes=True, **{'from': ' ', 'to': 'g'}) == {'changedCount': 0}
    assert call(service, 'tags.replace', noteIds=ids, **{'from': 'c D', 'to': 'e f'}) == {'changedCount': 2}
    assert tags(1) == ['a', 'b', 'e', 'f']
    assert old(native, 'replaceTags', notes=[int(ids[2])], tag_to_replace='a b', replace_with_tag='g') is None
    assert tags(2) == ['e', 'f', 'g']


def test_legacy_review_history_does_not_depend_on_page_cursors(native, monkeypatch):
    from plugin import runtime
    owner, service = native
    cards = [service.col.get_note(old(native, 'addNote', note=legacy_note(front))).card_ids()[0]
             for front in ('first', 'second', 'unreviewed')]
    # More rows than one reviews.list page, interleaved between two cards.
    rows = [[1700000000000 + index, cards[index % 2], -1, 3, 4, -60, 2500, 500, 1] for index in range(250)]
    old(native, 'insertReviews', reviews=rows)
    # Cursors that expire at once stand in for a read that outlasts them.
    monkeypatch.setattr(runtime, 'SNAPSHOT_SECONDS', -1)
    assert old(native, 'cardReviews', deck='Default', startID=rows[0][0]) == rows[1:]
    grouped = old(native, 'getReviewsOfCards', cards=[*cards, 999])
    for offset, card in enumerate(cards[:2]):
        assert [row['id'] for row in grouped[str(card)]] == [row[0] for row in rows[offset::2]]
    assert grouped[str(cards[0])][0] == {'id': rows[0][0], 'usn': -1, 'ease': 3, 'ivl': 4, 'lastIvl': -60,
                                         'factor': 2500, 'time': 500, 'type': 1}
    assert grouped[str(cards[2])] == grouped['999'] == []


@pytest.mark.parametrize('name', ['con.txt', 'Mixed Case.TXT', 'trailing dot.', 'a' * 125 + '.txt'])
def test_media_collisions_use_the_name_anki_stores(admitted, name):
    from tests_api.helpers import native_media_name
    owner, service, drain, work, notifications = admitted
    expected = native_media_name(service.media_filename(name))
    path = Path(service.col.media.dir()) / expected
    def store(data, collision):
        response = owner.runtime.dispatcher.request({'jsonrpc': '2.0', 'id': 1, 'method': 'media.store', 'params': {
            'filename': name, 'collision': collision, 'source': {'data': base64.b64encode(data).decode()}}})
        drain()
        return owner.runtime.operations.get(response.value['result']['operationId'])
    assert store(b'one', 'error')['result']['filename'] == expected
    conflict = store(b'two', 'error')
    assert conflict['state'] == 'failed' and conflict['error']['data']['type'] == 'conflict'
    assert store(b'two', 'replace')['result']['filename'] == expected and path.read_bytes() == b'two'
    assert store(b'three', 'rename')['result']['filename'] != expected
    # Legacy storeMediaFile replaces existing files by default.
    data = base64.b64encode(b'four').decode()
    assert old((owner, service), 'storeMediaFile', filename=name, data=data) == expected
    assert path.read_bytes() == b'four'


def test_statistics_summary_review_time_is_milliseconds(native):
    owner, service = native
    card = call(service, 'notes.create', **note_input('timed'))['cardIds'][0]
    prediction = call(service, 'scheduling.predict', cardId=card)
    call(service, 'scheduling.answer', cardId=card, rating='good', stateToken=prediction['stateToken'], elapsedMs=5000)
    assert service.col.db.scalar('select sum(time) from revlog') == 5000
    assert call(service, 'statistics.getSummary')['reviewTimeMs'] == 5000


def test_deck_counts_without_children_report_own_cards(native):
    owner, service = native
    parent, child = (call(service, 'decks.create', name=name) for name in ('Parent', 'Parent::Child'))
    for index in range(3):
        for deck in ('Parent', 'Parent::Child'):
            call(service, 'notes.create', **{**note_input(deck + str(index)), 'deck': {'name': deck}})
    call(service, 'deckPresets.update', preset={'id': '1'}, settings={'newPerDay': 3})
    combined = call(service, 'decks.getCounts', deck={'name': 'Parent'})
    own = call(service, 'decks.getCounts', deck={'name': 'Parent'}, includeChildren=False)
    # Child cards share the parent's limit, but the parent's own cards still fit it.
    assert (combined['new'], combined['total']) == (3, 6)
    assert (own['new'], own['learning'], own['review'], own['total']) == (3, 0, 0, 3)


@pytest.mark.parametrize('with_child', [False, True])
def test_deck_counts_without_children_count_learning_like_anki(native, with_child):
    owner, service = native
    parent = call(service, 'decks.create', name='Parent')
    if with_child:
        call(service, 'decks.create', name='Parent::Child')
        call(service, 'notes.create', **{**note_input('child'), 'deck': {'name': 'Parent::Child'}})
    stepping, preview = (int(call(service, 'notes.create', **{**note_input(front), 'deck': {'id': parent['id']}})['cardIds'][0])
                         for front in ('stepping', 'preview'))
    due = int(time.time()) - 60
    # v1 counts the two remaining steps; later schedulers count each card, including preview repeats.
    service.col.db.execute('update cards set type=1, queue=1, due=?, left=2002 where id=?', due, stepping)
    service.col.db.execute('update cards set type=1, queue=4, due=? where id=?', due, preview)
    combined = call(service, 'decks.getCounts', deck={'id': parent['id']})
    own = call(service, 'decks.getCounts', deck={'id': parent['id']}, includeChildren=False)
    assert combined['learning'] >= 2
    assert own['learning'] == combined['learning']


def test_note_type_edits_dedupe_references_and_validate_sort_field(native):
    owner, service = native
    model = service.col.models.by_name('Basic')
    before = model['css']
    result = call(service, 'noteTypes.replaceText', find='a', replace='aa', targets=['css'],
                  noteTypes=[{'name': 'Basic'}, {'id': str(model['id'])}])
    assert service.col.models.by_name('Basic')['css'] == before.replace('a', 'aa')
    assert result['changedCount'] == 1
    with pytest.raises(ApiError) as caught:
        call(service, 'noteTypes.create', name='Sorted', fields=[{'name': 'A'}], sortField='Missing',
             templates=[{'name': 'Card', 'questionHtml': '{{A}}', 'answerHtml': '{{A}}'}])
    assert caught.value.kind == 'validationFailed'
    assert service.col.models.by_name('Sorted') is None


def test_advanced_card_updates_reject_values_anki_cannot_store(native):
    owner, service = native
    card = call(service, 'notes.create', **note_input('limits'))['cardIds'][0]
    patches = [{'repetitions': 2 ** 33}, {'lapses': 2 ** 31}, {'intervalDays': 2 ** 31}]
    if hasattr(service.col.get_card(int(card)), 'custom_data'):
        # Anki limits custom data keys to eight bytes.
        patches.append({'customData': '{"averylongkey": 1}'})
    for patch in patches:
        with pytest.raises(ApiError) as caught:
            call(service, 'advanced.cards.update', cardId=card, patch=patch)
        assert caught.value.kind == 'validationFailed', patch
    stored = service.col.get_card(int(card))
    assert (stored.reps, stored.lapses, stored.ivl) == (0, 0, 0)


@pytest.mark.skipif(not hasattr(time, 'tzset'), reason='time.tzset is unavailable')
def test_scheduler_day_after_a_23_hour_dst_day(monkeypatch):
    from plugin.services import scheduler_day
    monkeypatch.setenv('TZ', 'America/New_York')
    time.tzset()
    try:
        # With rollover at midnight, the 23-hour day of 2026-03-08 ends at local midnight.
        cutoff = int(datetime.datetime(2026, 3, 9).timestamp())
        assert scheduler_day(cutoff) == datetime.date(2026, 3, 8)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_review_filters_select_kind_deck_tree_and_home_membership(native):
    owner, service = native
    col = service.col
    parent = call(service, 'decks.create', name='Parent')
    child = call(service, 'decks.create', name='Parent::Child')
    home, nested, moved = (int(call(service, 'notes.create', **note_input(front, deck={'id': deck['id']}))['cardIds'][0])
                           for front, deck in (('home', parent), ('nested', child), ('moved', parent)))
    did = col.decks.new_filtered('Filtered')
    deck = col.decks.get(did)
    deck['terms'] = [['cid:{}'.format(moved), 100, 0]]
    col.decks.save(deck)
    col.sched.rebuild_filtered_deck(did)
    base = 1700000000000
    # Two answers, a filtered-deck answer, then manual (4) and rescheduled (5) entries.
    kinds = [(home, 1), (nested, 1), (moved, 1), (home, 4), (nested, 5)]
    col.db.executemany('insert into revlog values (?,?,-1,3,1,0,2500,100,?)',
                       [(base + index, card, kind) for index, (card, kind) in enumerate(kinds)])
    def ids(**params):
        return [int(item['id']) - base for item in call(service, 'reviews.list', **params)['items']]
    assert ids(deck={'id': parent['id']}) == [0, 3]
    assert ids(deck={'id': parent['id']}, membership='home') == [0, 2, 3]
    assert ids(deck={'id': str(did)}) == [2]
    assert ids(deck={'id': parent['id']}, includeChildren=True) == [0, 1, 3, 4]
    assert ids(deck={'id': parent['id']}, includeChildren=True, includeManual=False) == [0, 1]
    assert ids(afterId=str(base + 1)) == [2, 3, 4]
    assert [item['kind'] for item in call(service, 'reviews.list', cardIds=[str(nested)])['items']] == ['review', 'rescheduled']
    assert call(service, 'reviews.getLatestId', deck={'id': parent['id']}) == {'id': str(base + 3)}
    assert call(service, 'reviews.getLatestId', deck={'id': parent['id']}, membership='home') == {'id': str(base + 3)}
    assert call(service, 'reviews.getLatestId', deck={'id': str(did)}) == {'id': str(base + 2)}


def test_preset_delete_requires_a_distinct_replacement_while_in_use(native):
    owner, service = native
    preset = call(service, 'deckPresets.create', name='Doomed')
    other = call(service, 'deckPresets.create', name='Other')
    deck = call(service, 'decks.create', name='Uses')
    call(service, 'deckPresets.assign', decks=[{'id': deck['id']}], preset={'id': preset['id']})
    for params in ({'preset': {'id': '1'}}, {'preset': {'id': preset['id']}},
                   {'preset': {'id': preset['id']}, 'replacement': {'id': preset['id']}}):
        with pytest.raises(ApiError) as caught:
            call(service, 'deckPresets.delete', **params)
        assert caught.value.kind == 'conflict'
    assert call(service, 'decks.get', deck={'id': deck['id']})['presetId'] == preset['id']
    assert call(service, 'deckPresets.delete', preset={'id': preset['id']}, replacement={'id': other['id']}) == {'changed': True}
    assert call(service, 'decks.get', deck={'id': deck['id']})['presetId'] == other['id']
    call(service, 'deckPresets.assign', decks=[{'id': deck['id']}], preset={'id': '1'})
    # An unused preset needs no replacement.
    call(service, 'deckPresets.delete', preset={'id': other['id']})
    assert {item['id'] for item in call(service, 'deckPresets.list')} == {'1'}
