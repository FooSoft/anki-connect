"""Native Anki domain services. No legacy action implementations live here."""
import base64
import copy
import hashlib
import json
import os
import re
import fnmatch
import time
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path

from . import compat
from .contract import SCHEMA
from .protocol import ApiError, error_record, timestamp


TYPES = {0: 'new', 1: 'learning', 2: 'review', 3: 'relearning'}
QUEUES = {0: 'new', 1: 'learning', 2: 'review', 3: 'dayLearning', 4: 'preview',
          -1: 'suspended', -2: 'buriedByScheduler', -3: 'buriedByUser'}
RATINGS = ('again', 'hard', 'good', 'easy')
FILTERED_POSITION_OFFSET = 100000
KINDS = ('learning', 'review', 'relearning', 'filtered', 'manual', 'rescheduled')
# Cards keep the user flag in the low three bits of their flags.
FLAG_MASK = 7
# Internal legacy note option. Public v1 schemas reject it, so only the legacy
# adapter can attach it after schema validation.
LEGACY_SKIP_CLOZE = 'x-legacySkipClozeChecks'
# Preserve Anki's legacy filename filter without its deprecated stripIllegal API.
MEDIA_ILLEGAL_CHARACTERS = re.compile(r'[][><:"/?*^\\|\0\r\n]')
FIELD_KEYS = {'fontFamily': 'font', 'fontSize': 'size', 'description': 'description',
              'sticky': 'sticky', 'rtl': 'rtl', 'plainText': 'plainText',
              'collapsed': 'collapsed', 'excludeFromSearch': 'excludeFromSearch'}
TEMPLATE_KEYS = {'questionHtml': 'qfmt', 'answerHtml': 'afmt', 'browserQuestionHtml': 'bqfmt',
                 'browserAnswerHtml': 'bafmt', 'browserFontFamily': 'bfont', 'browserFontSize': 'bsize'}
PRESET_KEYS = {
    'learnStepsMinutes': 'learn_steps', 'relearnStepsMinutes': 'relearn_steps',
    'fsrsParameters4': 'fsrs_params_4', 'fsrsParameters5': 'fsrs_params_5', 'fsrsParameters6': 'fsrs_params_6',
    'newPerDay': 'new_per_day', 'newPerDayMinimum': 'new_per_day_minimum',
    'reviewsPerDay': 'reviews_per_day', 'initialEase': 'initial_ease',
    'easyMultiplier': 'easy_multiplier', 'hardMultiplier': 'hard_multiplier', 'lapseMultiplier': 'lapse_multiplier',
    'intervalMultiplier': 'interval_multiplier', 'maximumIntervalDays': 'maximum_review_interval',
    'minimumLapseIntervalDays': 'minimum_lapse_interval', 'graduatingGoodDays': 'graduating_interval_good',
    'graduatingEasyDays': 'graduating_interval_easy', 'leechThreshold': 'leech_threshold',
    'answerTimeLimitSeconds': 'cap_answer_time_to_secs', 'desiredRetention': 'desired_retention',
    'historicalRetention': 'historical_retention', 'easyDaysPercentages': 'easy_days_percentages',
    'ignoreReviewsBefore': 'ignore_revlogs_before_date', 'parameterSearch': 'param_search',
    'questionDisplaySeconds': 'seconds_to_show_question', 'answerDisplaySeconds': 'seconds_to_show_answer',
    'disableAutoplay': 'disable_autoplay', 'showTimer': 'show_timer', 'stopTimerOnAnswer': 'stop_timer_on_answer',
    'waitForAudio': 'wait_for_audio', 'skipQuestionOnAnswerReplay': 'skip_question_when_replaying_answer',
    'buryNew': 'bury_new', 'buryReviews': 'bury_reviews', 'buryDayLearning': 'bury_interday_learning',
}

def enum_names(prefix, **names):
    return {public: prefix + native for public, native in names.items()}


# Values map to native enum names, not numbers: releases renumbered and renamed
# some options (23.10 stored relative overdueness as 7, later retrievability).
REVIEW_MIX = enum_names('REVIEW_MIX_', mixed='MIX_WITH_REVIEWS', afterReviews='AFTER_REVIEWS',
                        beforeReviews='BEFORE_REVIEWS')
PRESET_ENUMS = {
    'newInsertOrder': ('new_card_insert_order', enum_names('NEW_CARD_INSERT_ORDER_', due='DUE', random='RANDOM')),
    'newGatherOrder': ('new_card_gather_priority', enum_names(
        'NEW_CARD_GATHER_PRIORITY_', deck='DECK', lowestPosition='LOWEST_POSITION', highestPosition='HIGHEST_POSITION',
        randomNotes='RANDOM_NOTES', randomCards='RANDOM_CARDS', deckThenRandomNotes='DECK_THEN_RANDOM_NOTES')),
    'newSortOrder': ('new_card_sort_order', enum_names(
        'NEW_CARD_SORT_ORDER_', template='TEMPLATE', none='NO_SORT', templateThenRandom='TEMPLATE_THEN_RANDOM',
        randomNoteThenTemplate='RANDOM_NOTE_THEN_TEMPLATE', randomCard='RANDOM_CARD')),
    'reviewOrder': ('review_order', enum_names(
        'REVIEW_CARD_ORDER_', day='DAY', dayThenDeck='DAY_THEN_DECK', deckThenDay='DECK_THEN_DAY',
        intervalAscending='INTERVALS_ASCENDING', intervalDescending='INTERVALS_DESCENDING',
        easeAscending='EASE_ASCENDING', easeDescending='EASE_DESCENDING',
        retrievabilityAscending='RETRIEVABILITY_ASCENDING', random='RANDOM', added='ADDED',
        reverseAdded='REVERSE_ADDED', retrievabilityDescending='RETRIEVABILITY_DESCENDING',
        relativeOverdueness='RELATIVE_OVERDUENESS')),
    'newMix': ('new_mix', REVIEW_MIX),
    'dayLearningMix': ('interday_learning_mix', REVIEW_MIX),
    'leechAction': ('leech_action', enum_names('LEECH_ACTION_', suspend='SUSPEND', tagOnly='TAG_ONLY')),
    'questionAction': ('question_action', enum_names('QUESTION_ACTION_', showAnswer='SHOW_ANSWER',
                                                     showReminder='SHOW_REMINDER')),
    'answerAction': ('answer_action', enum_names(
        'ANSWER_ACTION_', buryCard='BURY_CARD', again='ANSWER_AGAIN', good='ANSWER_GOOD', hard='ANSWER_HARD',
        showReminder='SHOW_REMINDER')),
}
# Before 2.1.28 no descriptor exists; the JSON presets store only these enums.
LEGACY_PRESET_ENUMS = {'leech_action': {0: 'LEECH_ACTION_SUSPEND', 1: 'LEECH_ACTION_TAG_ONLY'}}


def native_preset_enum(native):
    """This release's {number: name} values of a native preset enum, or None when it lacks the option."""
    descriptor = compat.deck_config_descriptor()
    if descriptor is None:
        return LEGACY_PRESET_ENUMS.get(native)
    field = descriptor.fields_by_name.get(native)
    return None if field is None else {value.number: value.name for value in field.enum_type.values}


def preset_enum_value(public, number):
    """The public value of a native preset enum number, or None when this release's option has no public name."""
    native, names = PRESET_ENUMS[public]
    value = (native_preset_enum(native) or {}).get(number)
    return next((key for key, name in names.items() if value is not None and name == value), None)


def preset_enum_number(public, value):
    """The native number of a public preset enum value, rejecting options this release lacks."""
    native, names = PRESET_ENUMS[public]
    found = {name: number for number, name in (native_preset_enum(native) or {}).items()}.get(names[value])
    if found is None:
        raise ApiError('unsupportedCapability', 'This Anki release has no ' + public + ' option ' + value + '.')
    return found


def entity_id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9][0-9]{0,18}', value) or int(value) > 9223372036854775807:
        raise ApiError('invalidParams', 'Expected a positive signed 64-bit decimal ID.')
    return int(value)


def interval(value):
    return {'value': abs(value), 'unit': 'seconds' if value < 0 else 'days'}


def normalized_field(value):
    return unicodedata.normalize('NFC', compat.strip_html_media(value))


def created_note(note):
    return {'noteId': str(note.id), 'cardIds': [str(id) for id in note.card_ids()]}


def review_total(counts):
    """Reviews of every kind in one bucket of Anki's review graph."""
    return counts.learn + counts.relearn + counts.young + counts.mature + counts.filtered


def scheduler_day(cutoff):
    """The date of the scheduler day that ends at cutoff."""
    # Calendar arithmetic; a fixed 86400 seconds misses across 23-hour DST days.
    return datetime.fromtimestamp(cutoff).date() - timedelta(days=1)


def template_fields(text, names):
    """Mirror Anki's template tokens; its parsed tree is not exposed to Python."""
    directive = '{{=<% %>=}}'
    if text.lstrip().startswith(directive):
        text = text.lstrip()
        while text.startswith(directive):
            text = text[len(directive):]
        start, end = '<%', '%>'
    else:
        start, end = '{{', '}}'
    pattern = re.compile(re.escape(start) + r'(.*?)' + re.escape(end) + r'|<!--.*?-->', re.S)
    fields, stack = [], []
    for match in pattern.finditer(text):
        if match.group(1) is None:
            continue
        token = match.group(1).lstrip('{').strip()
        if len(token) >= 2 and token[0] in '#^/':
            name = token[1:].lstrip()
            if token[0] == '/':
                if not stack or stack.pop() != name:
                    raise ApiError('validationFailed', 'Mismatched template conditional.')
                continue
            stack.append(name)
        else:
            name = token.rsplit(':', 1)[-1]
        if name in names and name not in fields:
            fields.append(name)
    if stack:
        raise ApiError('validationFailed', 'Unclosed template conditional.')
    return fields


def structure_name_key(name, is_field):
    """Mirror the name identity Anki uses when it appends "+" to repeated field/template names."""
    name = unicodedata.normalize('NFC', name)
    if is_field:
        removed, leading = compat.field_name_rules()
        name = leading.sub('', removed.sub('', name)).rstrip()
    return name.casefold()


def require_unique_names(values, is_field):
    seen = {}
    for value in values:
        key = structure_name_key(value['name'], is_field)
        if key in seen:
            kind = 'field' if is_field else 'template'
            raise ApiError('validationFailed', f'Duplicate {kind} name: "{value["name"]}" is the same as "{seen[key]}" in Anki.')
        seen[key] = value['name']


class Services:
    def __init__(self, runtime, collection, session):
        self.runtime, self.col, self.session = runtime, collection, session
        self.changes = []
        self.undo_target = False

    def change(self, result):
        if result is None and not compat.reports_changes():
            # Writes before 2.1.45 return nothing; treat each one as a change.
            result = compat.LegacyChanges()
        if result is not None:
            self.changes.append(result.changes if hasattr(result, 'changes') else result)
            # Releases before 2.1.45 have no undo steps to group.
            if self.undo_target is not False and compat.has(self.col, 'undo_status'):
                if self.undo_target is None:
                    self.undo_target = self.col.undo_status().last_step
                else:
                    self.col.merge_undo_entries(self.undo_target)
        self.runtime.invalidate_predictions()
        return result

    def execute(self, method, params):
        params = dict(params)
        params.pop('session', None)
        handler = getattr(self, method.replace('.', '_'), None)
        if handler is None:
            raise ApiError('unsupportedCapability', 'No verified adapter for ' + method)
        reason = self.runtime.capability_reason(method, self.col)
        if reason:
            raise ApiError('unsupportedCapability', reason)
        previous_group = self.undo_target
        if SCHEMA['x-methods'][method]['undo'] in ('single', 'grouped'):
            self.undo_target = None
        try:
            return handler(**params)
        except ApiError:
            raise
        except Exception as error:
            if compat.is_not_found(error):
                raise ApiError('notFound', compat.error_message(error)) from error
            if method in ('packages.import', 'packages.export', 'media.get', 'media.delete') and isinstance(error, (OSError,) + compat.backend_errors()):
                raise ApiError('ioError', str(error)) from error
            raise
        finally:
            self.undo_target = previous_group

    def many(self, values, function, deduplicate=False):
        items, cache = [], {}
        for index, value in enumerate(values):
            key = json.dumps(value, sort_keys=True)
            if deduplicate and key in cache:
                items.append({'index': index, **copy.deepcopy(cache[key])})
                continue
            try:
                entry = {'result': function(value)}
            except Exception as error:
                if compat.is_not_found(error):
                    error = ApiError('notFound', compat.error_message(error))
                entry = {'error': error_record(error)}
            cache[key] = entry
            items.append({'index': index, **entry})
        return {'items': items}

    def note(self, id):
        return self.col.get_note(entity_id(id))

    def card(self, id):
        return self.col.get_card(entity_id(id))

    def resolve(self, reference, kind):
        manager = self.col.decks if kind == 'deck' else self.col.models
        if 'id' in reference:
            id = entity_id(reference['id'])
            value = manager.get(id, default=False) if kind == 'deck' else manager.get(id)
        else:
            value = manager.by_name(reference['name'])
        if value is None:
            raise ApiError('notFound', kind.title() + ' not found: ' + str(reference))
        value = copy.deepcopy(value)
        # 2.1.24-2.1.26 keep some deck and note type ids as strings.
        value['id'] = int(value['id'])
        return value

    def summary(self, value):
        return {'id': str(value['id']), 'name': value['name']}

    def collection_get(self):
        return {'profile': self.runtime.profile_name, 'session': self.session,
                'scheduler': 'fsrs' if self.col.get_config('fsrs', False) else 'sm2'}

    def note_record(self, note):
        return {'id': str(note.id), 'noteType': self.summary(note.note_type()),
                'fields': dict(note.items()), 'tags': list(note.tags),
                'cardIds': [str(id) for id in note.card_ids()], 'modifiedAt': timestamp(note.mod)}

    def notes_get(self, id):
        return self.note_record(self.note(id))

    def notes_getMany(self, ids):
        return self.many(ids, self.notes_get)

    def page(self, ids, method, params):
        return self.runtime.page(ids, method, params, self.session)

    def search(self, kind, query, limit=100, cursor=None, sort=None):
        params = {'query': query, 'limit': limit, 'sort': sort}
        if cursor:
            return self.page(None, kind + '.search', {**params, 'cursor': cursor})
        order = False
        if sort:
            if not compat.has(self.col, 'get_browser_column'):
                raise ApiError('unsupportedCapability', 'Sorting by browser column requires Anki 2.1.45 or later.')
            from anki.collection import BrowserColumns
            order = self.col.get_browser_column(sort['column'])
            if order is None:
                raise ApiError('invalidParams', 'Unknown browser sort column.')
            sorting = compat.column_sorting(order, kind)
            if sorting == BrowserColumns.SORTING_NONE:
                raise ApiError('invalidParams', 'Browser sort column does not support this search.')
        try:
            ids = list(compat.find_ids(self.col, kind, query, order,
                                       reverse=bool(sort and sort['direction'] == 'descending')))
        except Exception as error:
            raise ApiError('invalidSearch', str(error)) from error
        if sort is None:
            ids.sort()
        return self.page(ids, kind + '.search', params)

    def notes_search(self, **params):
        return self.search('notes', **params)

    def cards_search(self, **params):
        return self.search('cards', **params)

    def prepare_note(self, data):
        model = self.resolve(data['noteType'], 'noteType')
        deck = self.resolve(data['deck'], 'deck')
        if deck.get('dyn'):
            raise ApiError('validationFailed', 'Cannot add a note to a filtered deck.')
        note = self.col.new_note(model)
        for name, value in data['fields'].items():
            if name not in note:
                raise ApiError('validationFailed', 'Unknown field: ' + name)
            note[name] = value
        note.tags = list(data.get('tags', []))
        return note, deck

    def empty_questions(self, note):
        from anki.utils import to_json_bytes
        if not compat.renders_uncommitted(self.col):
            # 2.1.24-2.1.26 add only templates whose required fields are filled.
            return not self.col.findTemplates(note)
        model = note.note_type()
        templates = model['tmpls']
        if model['type'] == 1:
            # Native cloze ordinal enumeration, including fallback card 0.
            ordinals = set(n - 1 for n in compat.cloze_numbers(self.col, note)) or {0}
            templates = [{**templates[0], 'ord': index} for index in sorted(ordinals)]
        return all(compat.rendered_empty(compat.render_uncommitted(
            self.col, note._to_backend_note(), template['ord'], to_json_bytes(template), fill_empty=False))
            for template in templates)

    def duplicate_scope(self, policy, deck):
        """Deck ids a deck-scoped duplicate policy covers, or None for the whole collection."""
        if policy.get('scope', 'collection') != 'deck':
            return None
        target = self.resolve(policy.get('deck', self.summary(deck)), 'deck')['id']
        ids = {target}
        if policy.get('includeChildren', False):
            ids.update(id for _, id in self.col.decks.children(target))
        return ids

    def validate_note_data(self, note, deck, data):
        return self.validation(note, deck, data.get('duplicates'), data.get('rejectEmptyQuestions', True),
                               data.get(LEGACY_SKIP_CLOZE) is not True)

    def validation(self, note, deck, policy, reject_empty, cloze_checks=True):
        result = int(note.fields_check())
        reasons = {1: 'emptyFirstField', 3: 'missingCloze', 4: 'notClozeNoteType', 5: 'notClozeField'}
        # Legacy deck/all-model duplicate checks never ran Anki's cloze checks.
        skipped = () if cloze_checks else (3, 4, 5)
        issues = []
        if result in reasons and result not in skipped:
            issues.append({'type': reasons[result], 'message': 'Anki field validation: ' + reasons[result]})
        elif result not in (0, 2) + skipped:
            raise ApiError('unsupportedCapability', 'Unknown native field validation result.')
        duplicates = []
        policy = policy or {}
        source = normalized_field(note.fields[0])
        if not policy.get('allow', False):
            candidates = self.col.db.list('select id from notes where csum=? and id!=?', compat.field_checksum(note.fields[0]), note.id)
            scope_decks = self.duplicate_scope(policy, deck)
            for id in candidates:
                other = self.col.get_note(id)
                if not policy.get('acrossNoteTypes', False) and int(other.mid) != int(note.mid):
                    continue
                if normalized_field(other.fields[0]) != source:
                    continue
                if scope_decks is not None and not any((card.odid or card.did) in scope_decks for card in other.cards()):
                    continue
                duplicates.append(str(id))
            if duplicates:
                issues.append({'type': 'duplicate', 'message': 'A matching note exists.'})
        if reject_empty and not issues and self.empty_questions(note):
            issues.append({'type': 'emptyQuestions', 'message': 'All generated questions are empty.'})
        return {'valid': not issues, 'issues': issues, 'duplicateNoteIds': duplicates}

    def notes_validate(self, note):
        native, deck = self.prepare_note(note)
        return self.validate_note_data(native, deck, note)

    def notes_validateMany(self, notes):
        return self.many(notes, self.notes_validate)

    def notes_create(self, **data):
        note, deck = self.prepare_note(data)
        validation = self.validate_note_data(note, deck, data)
        if not validation['valid']:
            raise ApiError('validationFailed', 'Note cannot be created.', validation)
        self.change(self.col.add_note(note, deck['id']))
        return created_note(note)

    def notes_createMany(self, notes, atomic=False):
        if not atomic:
            return self.many(notes, lambda data: self.notes_create(**data))
        prepared, errors = self.prepare_notes(notes)
        if errors:
            raise ApiError('validationFailed', 'Atomic batch validation failed.', {'items': errors})
        if prepared:
            self.add_notes(prepared)
        return {'items': [{'index': index, 'result': created_note(request.note)} for index, request in enumerate(prepared)]}

    def add_notes(self, requests):
        if compat.has(self.col, 'add_notes'):
            return self.change(self.col.add_notes(requests))
        # Before 23.10, add one at a time in a single undo step and remove partial
        # batches within that step, so undoing a failed batch restores nothing.
        added, previous_group = [], self.undo_target
        if previous_group is False:
            self.undo_target = None
        try:
            for request in requests:
                self.change(self.col.add_note(request.note, request.deck_id))
                added.append(request.note.id)
        except BaseException:
            if added:
                self.change(self.col.remove_notes(added))
            raise
        finally:
            if previous_group is False:
                self.undo_target = False

    def prepare_notes(self, notes):
        """Validate an ordered batch without writing it, including duplicates."""
        prepared, errors, seen = [], [], []
        for index, data in enumerate(notes):
            try:
                note, deck = self.prepare_note(data)
                validation = self.validate_note_data(note, deck, data)
                policy = data.get('duplicates', {})
                if not policy.get('allow', False):
                    source = normalized_field(note.fields[0])
                    scope_decks = self.duplicate_scope(policy, deck)
                    for old_note, old_deck in seen:
                        if source != normalized_field(old_note.fields[0]):
                            continue
                        if not policy.get('acrossNoteTypes', False) and int(old_note.mid) != int(note.mid):
                            continue
                        if scope_decks is not None and old_deck['id'] not in scope_decks:
                            continue
                        validation['valid'] = False
                        validation['issues'].append({'type': 'duplicate', 'message': 'Duplicate within batch.'})
                if not validation['valid']:
                    raise ApiError('validationFailed', 'Invalid note.', validation)
                prepared.append(compat.AddNoteRequest(note=note, deck_id=deck['id']))
                seen.append((note, deck))
            except Exception as error:
                errors.append({'index': index, 'error': error_record(error)})
        return prepared, errors

    def notes_update(self, id, patch):
        note = self.note(id)
        for name, value in patch.get('fields', {}).items():
            if name not in note:
                raise ApiError('validationFailed', 'Unknown field: ' + name)
            note[name] = value
        if 'tags' in patch:
            note.tags = patch['tags']
        self.change(self.col.update_note(note))
        return self.note_record(self.note(id))

    def notes_delete(self, ids):
        def delete(id):
            self.note(id)
            self.change(self.col.remove_notes([entity_id(id)]))
            return {'changed': True}
        return self.many(ids, delete, True)

    def notes_planConversion(self, source, target):
        old, new = self.resolve(source, 'noteType'), self.resolve(target, 'noteType')
        info = compat.change_notetype_info(self.col, old['id'], new['id'])
        def maps(key, indices):
            return [{'target': item['name'], 'source': old[key][index]['name'] if index >= 0 else None}
                    for item, index in zip(new[key], indices)]
        return {'source': self.summary(old), 'target': self.summary(new),
                'fields': maps('flds', info.input.new_fields), 'templates': maps('tmpls', info.input.new_templates),
                'token': self.runtime.token('conversion', [old, new])}

    def notes_convert(self, ids, target, fields, templates, planToken):
        if not ids:
            return {'changedCount': 0}
        notes = [self.note(id) for id in ids]
        old = self.resolve({'id': str(notes[0].mid)}, 'noteType')
        new = self.resolve(target, 'noteType')
        if any(int(note.mid) != old['id'] for note in notes):
            raise ApiError('validationFailed', 'Conversion requires one source note type.')
        self.runtime.check_token(planToken, 'conversion', [old, new])
        info = compat.change_notetype_info(self.col, old['id'], new['id'])
        def indices(mapping, key):
            if key == 'tmpls' and compat.field(info.input, 'is_cloze', old['type'] == 1 or new['type'] == 1):
                if mapping:
                    raise ApiError('invalidParams', 'Native cloze conversion requires an empty template map.')
                return []
            by_name = {entry['target']: entry['source'] for entry in mapping}
            if len(by_name) != len(mapping) or set(by_name) != {item['name'] for item in new[key]}:
                raise ApiError('invalidParams', 'Mappings must cover every target once.')
            source_names = [item['name'] for item in old[key]]
            chosen = [by_name[item['name']] for item in new[key]]
            used = [name for name in chosen if name is not None]
            if len(used) != len(set(used)) or any(name not in source_names for name in used):
                raise ApiError('invalidParams', 'Invalid/duplicate source mapping.')
            return [source_names.index(name) if name is not None else -1 for name in chosen]
        request = info.input
        request.note_ids.extend(entity_id(id) for id in ids)
        request.new_fields[:] = indices(fields, 'flds')
        request.new_templates[:] = indices(templates, 'tmpls')
        self.change(compat.change_notetype_of_notes(self.col, request))
        return {'changedCount': len(set(ids))}

    def notes_findEmpty(self, criterion, query='', limit=100, cursor=None):
        params = {'criterion': criterion, 'query': query, 'limit': limit}
        if cursor:
            return self.page(None, 'notes.findEmpty', {**params, 'cursor': cursor})
        matches = []
        try:
            ids = self.col.find_notes(query)
        except Exception as error:
            raise ApiError('invalidSearch', str(error)) from error
        for id in ids:
            note = self.col.get_note(id)
            if ((criterion == 'noCards' and not note.card_ids()) or
                (criterion == 'allFieldsEmpty' and all(not normalized_field(value).strip() for value in note.fields)) or
                (criterion == 'allQuestionsEmpty' and self.empty_questions(note))):
                matches.append(id)
        return self.page(sorted(matches), 'notes.findEmpty', params)

    def tags_list(self):
        return list(self.col.tags.all())

    def mutate_tags(self, noteIds, tags, remove):
        def mutate(id):
            note = self.note(id)
            before = list(note.tags)
            for tag in [part for entry in tags for part in self.col.tags.split(entry)]:
                note.remove_tag(tag) if remove else note.has_tag(tag) or note.add_tag(tag)
            if before != note.tags:
                self.change(self.col.update_note(note))
            return {'changed': before != note.tags}
        return self.many(noteIds, mutate, True)

    def tags_add(self, noteIds, tags):
        return self.mutate_tags(noteIds, tags, False)

    def tags_remove(self, noteIds, tags):
        return self.mutate_tags(noteIds, tags, True)

    def tags_replace(self, **params):
        ids = params.get('noteIds') if 'noteIds' in params else [str(id) for id in self.col.find_notes('')]
        changed, old = [], [tag.lower() for tag in self.col.tags.split(params['from'])]
        for id in set(ids):
            note = self.note(id)
            if old and all(note.has_tag(tag) for tag in old):
                note.tags = [tag for tag in note.tags if tag.lower() not in old]
                note.add_tag(params['to'])
                changed.append(note)
        if not hasattr(self.col, 'update_notes'):
            # 2.1.45 updates one note at a time; change() merges them into one undo step.
            for note in changed:
                self.change(self.col.update_note(note))
        elif changed:
            self.change(self.col.update_notes(changed))
        return {'changedCount': len(changed)}

    def tags_deleteUnused(self):
        out = self.change(compat.clear_unused_tags(self.col))
        return {'changedCount': out.count}

    def state_record(self, card):
        queue = QUEUES.get(card.queue)
        if queue is None or card.type not in TYPES:
            raise ApiError('unsupportedCapability', 'Unknown card scheduling state.')
        underlying = card.queue if card.queue >= 0 else card.type
        if card.odid and card.due < 0:
            # Filtered builds replace due with -100000 + build order; the home due moves to odue.
            due = {'kind': 'position', 'position': max(0, card.due + FILTERED_POSITION_OFFSET)}
        elif underlying == 0:
            due = {'kind': 'position', 'position': max(0, card.due)}
        elif card.queue in (1, 4) or (card.queue < 0 and card.type in (1, 3) and card.due > 1000000000):
            due = {'kind': 'timestamp', 'at': timestamp(card.due)}
        else:
            due = {'kind': 'day', 'day': card.due}
        seconds = None
        if card.type in (1, 3):
            seconds = compat.learning_seconds(self.col, card)
        # FSRS card state arrived in 23.10.
        memory = getattr(card, 'memory_state', None)
        return {'type': TYPES[card.type], 'queue': queue, 'due': due, 'intervalDays': card.ivl,
                'learningIntervalSeconds': seconds, 'remainingSteps': card.left, 'repetitions': card.reps,
                'lapses': card.lapses, 'sm2EasePermille': card.factor,
                'fsrsMemory': {'difficulty': memory.difficulty, 'stabilityDays': memory.stability} if memory else None,
                'desiredRetention': getattr(card, 'desired_retention', None)}

    def card_record(self, card):
        return {'id': str(card.id), 'noteId': str(card.nid), 'deck': self.summary(self.resolve({'id': str(card.did)}, 'deck')),
                'homeDeck': self.summary(self.resolve({'id': str(card.odid)}, 'deck')) if card.odid else None,
                'templateIndex': card.ord, 'flags': card.flags & FLAG_MASK, 'modifiedAt': timestamp(card.mod),
                'scheduling': self.state_record(card)}

    def cards_get(self, id):
        return self.card_record(self.card(id))

    def cards_getMany(self, ids):
        return self.many(ids, self.cards_get)

    def cards_render(self, id):
        card = self.card(id)
        return {'cardId': id, 'questionHtml': card.question(), 'answerHtml': card.answer(), 'css': card.note_type()['css']}

    def cards_move(self, ids, deck):
        target = self.resolve(deck, 'deck')
        if target.get('dyn'):
            raise ApiError('invalidState', 'Filtered decks cannot be move destinations.')
        def move(id):
            card = self.card(id)
            changed = bool(card.odid or card.did != target['id'])
            if changed:
                self.change(self.col.set_deck([card.id], target['id']))
            return {'changed': changed}
        return self.many(ids, move, True)

    def cards_setSuspended(self, ids, suspended):
        def mutate(id):
            card = self.card(id)
            changed = (card.queue == -1) != suspended
            if changed:
                operation = self.col.sched.suspend_cards if suspended else self.col.sched.unsuspend_cards
                self.change(operation([card.id]))
            return {'changed': changed}
        return self.many(ids, mutate, True)

    def cards_setFlags(self, ids, flag):
        def mutate(id):
            card = self.card(id)
            changed = card.flags & FLAG_MASK != flag
            if changed:
                self.change(self.col.set_user_flag_for_cards(flag, [card.id]))
            return {'changed': changed}
        return self.many(ids, mutate, True)

    def scheduling_get(self, cardId):
        return self.state_record(self.card(cardId))

    def scheduling_getQueue(self, fetchLimit=1):
        queued = self.col.sched.get_queued_cards(fetch_limit=fetchLimit)
        cards = [{'cardId': str(item.card.id), 'queue': QUEUES[item.queue]}
                 for item in queued.cards]
        return {'cards': cards, 'newCount': queued.new_count,
                'learningCount': queued.learning_count, 'reviewCount': queued.review_count}

    def scheduling_predict(self, cardId):
        card = self.card(cardId)
        states = compat.scheduling_states(self.col, card.id)
        labels = self.col._backend.describe_next_states(states)
        answers = []
        for rating, label in zip(RATINGS, labels):
            state = getattr(states, rating)
            native = state.normal
            if compat.which(state) == 'filtered':
                if compat.which(state.filtered) == 'preview':
                    amount = {'value': state.filtered.preview.scheduled_secs, 'unit': 'seconds'}
                    answers.append({'rating': rating, 'label': label, 'interval': amount})
                    continue
                native = state.filtered.rescheduling.original_state
            kind = compat.which(native)
            if kind == 'review':
                amount = {'value': native.review.scheduled_days, 'unit': 'days'}
            elif kind == 'learning':
                amount = {'value': native.learning.scheduled_secs, 'unit': 'seconds'}
            elif kind == 'relearning':
                amount = {'value': native.relearning.learning.scheduled_secs, 'unit': 'seconds'}
            else:
                amount = None
            answers.append({'rating': rating, 'label': label, 'interval': amount})
        token = self.runtime.token('scheduler', self.scheduler_state(card, states))
        return {'cardId': cardId, 'source': 'scheduler', 'stateToken': token, 'answers': answers}

    def scheduler_state(self, card, states):
        """What a state token binds: an answer must see the card and states its prediction described."""
        return [card._to_backend_card().SerializeToString().hex(), states.SerializeToString().hex(), self.col.sched.today]

    def scheduling_getDue(self, cardId, includeLearnAhead=False):
        card = self.card(cardId)
        now = time.time()
        due = False
        ahead = False
        if card.queue in (1, 4):
            due = card.due <= now
            ahead = not due and card.due <= now + self.col.get_config('collapseTime', 1200)
        elif card.queue in (2, 3):
            due = card.due <= self.col.sched.today
        return {'cardId': cardId, 'dueNow': due, 'available': due or card.queue == 0 or (includeLearnAhead and ahead), 'learnAhead': ahead}

    def scheduling_answer(self, cardId, rating, stateToken, elapsedMs=0):
        from anki.scheduler.v3 import CardAnswer
        card = self.card(cardId)
        if card.queue < 0 or card.queue == 4:
            raise ApiError('invalidState', 'This card cannot be answered outside the reviewer.')
        if self.runtime.active_reviewer_card == card.id:
            raise ApiError('invalidState', 'Use reviewer.answer for the active GUI card.')
        states = compat.scheduling_states(self.col, card.id)
        self.runtime.check_token(stateToken, 'scheduler', self.scheduler_state(card, states))
        card.start_timer()
        native_rating = {'again': CardAnswer.AGAIN, 'hard': CardAnswer.HARD,
                         'good': CardAnswer.GOOD, 'easy': CardAnswer.EASY}[rating]
        answer = self.col.sched.build_answer(card=card, states=states, rating=native_rating)
        maximum = card.time_limit()
        answer.milliseconds_taken = min(elapsedMs, maximum)
        previous_reviews = set(self.col.db.list('select id from revlog where cid=?', card.id))
        self.change(self.col.sched.answer_card(answer))
        review_id = self.new_review_id(card.id, previous_reviews)
        return {'cardId': cardId, 'reviewId': str(review_id) if review_id else None, 'scheduling': self.state_record(self.card(cardId))}

    def new_review_id(self, card_id, previous_reviews):
        # Native and Python clocks can disagree on Windows, and imported history
        # can contain later timestamps. The highest ID need not be this answer.
        return next((id for id in self.col.db.list('select id from revlog where cid=?', card_id)
                     if id not in previous_reviews), None)

    def scheduling_answerMany(self, answers):
        return self.many(answers, lambda data: self.scheduling_answer(**data))

    def scheduling_repositionNewCards(self, cardIds, startingFrom, stepSize=1, randomize=False, shiftExisting=False):
        cards = [self.card(id) for id in dict.fromkeys(cardIds)]
        if any(card.type != 0 or card.queue != 0 or card.odid for card in cards):
            raise ApiError('invalidState', 'Repositioning requires active new cards outside filtered decks.')
        if startingFrom + (len({card.nid for card in cards}) - 1) * stepSize > 2147483647:
            raise ApiError('invalidParams', 'New card positions exceed the supported range.')
        if shiftExisting:
            # Native shifting uses the card count (including siblings), and
            # includes suspended, buried and filtered new cards across decks.
            shift = len(cards) * stepSize
            highest = self.col.db.scalar('select max(due) from cards where type=0 and due>=?', startingFrom)
            if shift > 4294967295 or (highest is not None and highest + shift > 2147483647):
                raise ApiError('invalidParams', 'Shifted new card positions exceed the supported range.')
        out = self.change(self.col.sched.reposition_new_cards(
            card_ids=[card.id for card in cards], starting_from=startingFrom,
            step_size=stepSize, randomize=randomize, shift_existing=shiftExisting))
        return {'changedCount': out.count}

    def scheduling_reset(self, cardIds, restorePosition=True, resetCounts=False, log=True):
        if resetCounts and not compat.resets_counts():
            raise ApiError('unsupportedCapability', 'Resetting review counts requires Anki 2.1.50.')
        def reset(id):
            card = self.card(id)
            self.change(compat.schedule_cards_as_new(self.col, [card.id], restorePosition, resetCounts, log))
            return {'changed': True}
        return self.many(cardIds, reset, True)

    def scheduling_setDueDate(self, cardIds, days):
        def set_due(id):
            from anki.errors import InvalidInput
            card = self.card(id)
            try:
                self.change(compat.set_due_date(self.col, [card.id], days))
            except InvalidInput as error:
                raise ApiError('invalidParams', compat.error_message(error)) from error
            return {'changed': True}
        return self.many(cardIds, set_due, True)

    def deck_record(self, deck):
        return {**self.summary(deck), 'kind': 'filtered' if deck.get('dyn') else 'normal',
                'presetId': str(deck['conf']) if not deck.get('dyn') else None}

    def decks_list(self):
        return [self.decks_get({'id': str(deck.id)}) for deck in self.col.decks.all_names_and_ids()]

    def decks_get(self, deck):
        return self.deck_record(self.resolve(deck, 'deck'))

    def decks_create(self, name):
        out = self.change(self.col.decks.add_normal_deck_with_name(name))
        return self.decks_get({'id': str(out.id)})

    def decks_update(self, deck, name):
        value = self.resolve(deck, 'deck')
        other = self.col.decks.id_for_name(name)
        if other and other != value['id']:
            raise ApiError('conflict', 'A deck with this name exists.')
        # Before 2.1.45 rename takes the deck dictionary.
        # Before 2.1.28 renaming changes only the dict it is given, so pass the registered one.
        self.change(self.col.decks.rename(value['id'] if compat.reports_changes() else self.col.decks.get(value['id']), name))
        return self.decks_get({'id': str(value['id'])})

    def decks_delete(self, decks, deleteCards):
        def delete(reference):
            value = self.resolve(reference, 'deck')
            self.change(self.col.decks.remove([value['id']]))
            return {'changed': True}
        return self.many(decks, delete, True)

    def decks_getCounts(self, deck, includeChildren=True):
        value = self.resolve(deck, 'deck')
        def find(node):
            if node.deck_id == value['id']:
                return node
            for child in node.children:
                match = find(child)
                if match:
                    return match
        node = find(self.col.sched.deck_due_tree())
        if not node:
            raise ApiError('notFound', 'Deck counts unavailable.')
        counts = [node.new_count, node.learn_count, node.review_count]
        if not includeChildren and node.children:
            # The node's counts are limited across its subtree, so subtracting
            # children undercounts; cap the deck's own due cards by them instead.
            # Learning follows Anki's due counts: v1 counts intraday learning steps,
            # later schedulers count cards, including preview repeats.
            today = self.col.sched.today
            ahead = int(time.time()) + int(self.col.get_config('collapseTime', 1200))
            intraday = 'left / 1000' if getattr(self.col.sched, 'name', None) == 'std' else '1'
            own = self.col.db.first(
                'select sum(queue = 0), sum(case when queue = 1 and due < ? then ' + intraday + ' '
                'when queue = 4 and due <= ? then 1 when queue = 3 and due <= ? then 1 else 0 end), '
                'sum(queue = 2 and due <= ?) from cards where did = ?', ahead, ahead, today, today, value['id'])
            counts = [min(count, mine or 0) for count, mine in zip(counts, own)]
        dids = [value['id']] + ([id for _, id in self.col.decks.children(value['id'])] if includeChildren else [])
        total = sum(self.col.db.scalar('select count(*) from cards where did=?', id) for id in dids)
        return {'deckId': str(value['id']), **dict(zip(['new', 'learning', 'review'], counts)), 'total': total}

    def noteTypes_list(self):
        return [{'id': str(value.id), 'name': value.name} for value in self.col.models.all_names_and_ids()]

    def type_record(self, model):
        fields = []
        for field in model['flds']:
            fields.append({'name': field['name'], **{public: field.get(native, '' if public == 'description' else False)
                                                    for public, native in FIELD_KEYS.items()}})
        templates = []
        for template in model['tmpls']:
            templates.append({'name': template['name'], **{public: (template.get(native) or (20 if public == 'browserFontSize' else 'Arial' if public == 'browserFontFamily' else ''))
                                                          for public, native in TEMPLATE_KEYS.items()},
                              'deck': {'id': str(template['did'])} if template.get('did') else None})
        return {**self.summary(model), 'kind': 'cloze' if model['type'] else 'normal', 'fields': fields,
                'templates': templates, 'css': model['css'], 'sortField': model['flds'][model['sortf']]['name'],
                'latexHeader': model.get('latexPre', ''), 'latexFooter': model.get('latexPost', ''),
                'latexSvg': bool(model.get('latexsvg', False)), 'modifiedAt': timestamp(model['mod'])}

    def noteTypes_get(self, noteType):
        return self.type_record(self.resolve(noteType, 'noteType'))

    def fill_field(self, target, source):
        target['name'] = source.get('name', target['name'])
        for public, native in FIELD_KEYS.items():
            if public in source:
                target[native] = source[public]

    def fill_template(self, target, source):
        target['name'] = source.get('name', target['name'])
        for public, native in TEMPLATE_KEYS.items():
            if public in source:
                target[native] = source[public]
        if 'deck' in source:
            target['did'] = self.resolve(source['deck'], 'deck')['id'] if source['deck'] else None

    def noteTypes_create(self, name, fields, templates, kind='normal', css='', sortField=None, latexHeader='', latexFooter='', latexSvg=False):
        if self.col.models.by_name(name):
            raise ApiError('conflict', 'Note type already exists.')
        model = self.col.models.new(name)
        model.update(type=int(kind == 'cloze'), css=css, latexPre=latexHeader, latexPost=latexFooter, latexsvg=latexSvg)
        for data in fields:
            field = self.col.models.new_field(data['name'])
            self.fill_field(field, data)
            self.col.models.add_field(model, field)
        for data in templates:
            template = self.col.models.new_template(data['name'])
            self.fill_template(template, data)
            self.col.models.add_template(model, template)
        require_unique_names(model['flds'], True)
        require_unique_names(model['tmpls'], False)
        names = [field['name'] for field in model['flds']]
        if sortField and sortField not in names:
            raise ApiError('validationFailed', 'Unknown sort field.')
        model['sortf'] = names.index(sortField) if sortField else 0
        out = self.change(self.col.models.add_dict(model))
        return self.noteTypes_get({'id': str(out.id)})

    def noteTypes_update(self, noteType, patch):
        model = self.resolve(noteType, 'noteType')
        mapping = {'name': 'name', 'css': 'css', 'latexHeader': 'latexPre', 'latexFooter': 'latexPost', 'latexSvg': 'latexsvg'}
        if 'name' in patch:
            other = self.col.models.by_name(patch['name'])
            if other and int(other['id']) != model['id']:
                raise ApiError('conflict', 'Note type name exists.')
        for key, value in patch.items():
            if key == 'sortField':
                names = [field['name'] for field in model['flds']]
                if value not in names:
                    raise ApiError('validationFailed', 'Sort field not found.')
                model['sortf'] = names.index(value)
            else:
                model[mapping[key]] = value
        self.change(self.col.models.update_dict(model))
        return self.noteTypes_get({'id': str(model['id'])})

    def noteTypes_editStructure(self, noteType, edits):
        model = self.resolve(noteType, 'noteType')
        for edit in edits:
            is_field = edit['op'].endswith('Field')
            key = 'flds' if is_field else 'tmpls'
            values = model[key]
            verb = edit['op'].replace('Field' if is_field else 'Template', '')
            if verb == 'add':
                data = edit['field' if is_field else 'template']
                value = self.col.models.new_field(data['name']) if is_field else self.col.models.new_template(data['name'])
                (self.fill_field if is_field else self.fill_template)(value, data)
                index = edit.get('index', len(values))
                if index > len(values):
                    raise ApiError('validationFailed', 'Insertion index out of range.')
                values.insert(index, value)
            else:
                value = next((value for value in values if value['name'] == edit['name']), None)
                if value is None:
                    raise ApiError('notFound', 'Field/template not found.')
                if verb == 'update':
                    patch = edit['patch']
                    if is_field and 'name' in patch:
                        self.col.models.rename_field(model, value, patch['name'])
                    (self.fill_field if is_field else self.fill_template)(value, patch)
                elif verb == 'remove':
                    values.remove(value)
                elif verb == 'move':
                    if edit['index'] >= len(values):
                        raise ApiError('validationFailed', 'Move index out of range.')
                    values.remove(value)
                    values.insert(edit['index'], value)
            if not values:
                raise ApiError('validationFailed', 'A note type must keep at least one ' + ('field.' if is_field else 'template.'))
            require_unique_names(values, is_field)
        self.change(self.col.models.update_dict(model))
        return self.noteTypes_get({'id': str(model['id'])})

    def noteTypes_getTemplateUsage(self, noteType):
        model = self.resolve(noteType, 'noteType')
        names = {field['name'] for field in model['flds']}
        result = []
        for template in model['tmpls']:
            fields = [template_fields(template[key], names) for key in ('qfmt', 'afmt')]
            result.append({'templateName': template['name'], 'questionFields': fields[0], 'answerFields': fields[1]})
        return result

    def noteTypes_replaceText(self, find, replace, noteTypes=None, allNoteTypes=False, targets=('question', 'answer', 'css')):
        references = noteTypes if noteTypes is not None else self.noteTypes_list()
        changed, seen = 0, set()
        for reference in references:
            model = self.resolve(reference, 'noteType')
            # A repeated reference must not apply the replacement twice.
            if model['id'] in seen:
                continue
            seen.add(model['id'])
            before = copy.deepcopy(model)
            if 'css' in targets:
                model['css'] = model['css'].replace(find, replace)
            for template in model['tmpls']:
                for target, key in [('question', 'qfmt'), ('answer', 'afmt')]:
                    if target in targets:
                        template[key] = template[key].replace(find, replace)
            if model != before:
                self.change(self.col.models.update_dict(model))
                changed += 1
        return {'changedCount': changed}

    def noteTypes_deleteUnused(self, noteTypes):
        def delete(reference):
            model = self.resolve(reference, 'noteType')
            if self.col.models.use_count(model):
                raise ApiError('conflict', 'Note type is in use.')
            self.change(self.col.models.remove(model['id']))
            return {'changed': True}
        return self.many(noteTypes, delete, True)

    def preset(self, reference):
        values = self.col.decks.all_config()
        value = next((value for value in values if str(value['id']) == reference.get('id') or value['name'] == reference.get('name')), None)
        if value is None:
            raise ApiError('notFound', 'Preset not found.')
        return self.col._backend.get_deck_config(value['id'])

    def preset_record(self, config):
        settings = {}
        # Settings this Anki release does not define are omitted.
        native_fields = config.config.DESCRIPTOR.fields_by_name
        for public, native in PRESET_KEYS.items():
            if native in native_fields:
                value = getattr(config.config, native)
                settings[public] = list(value) if compat.repeated(native_fields[native]) else value
        for public, (native, names) in PRESET_ENUMS.items():
            if native in native_fields:
                value = preset_enum_value(public, getattr(config.config, native))
                if value is not None:
                    settings[public] = value
        return {'id': str(config.id), 'name': config.name, 'settings': settings, 'modifiedAt': timestamp(config.mtime_secs)}

    def deckPresets_list(self):
        return [self.summary(value) for value in self.col.decks.all_config()]

    def deckPresets_get(self, preset):
        return self.preset_record(self.preset(preset))

    def preset_update_request(self, deck_id, configs=(), remove=(), reschedule=False):
        from anki.decks import UpdateDeckConfigs
        if reschedule and 'fsrs_reschedule' not in UpdateDeckConfigs.DESCRIPTOR.fields_by_name:
            raise ApiError('unsupportedCapability', 'This Anki release cannot reschedule cards with FSRS.')
        current = self.col.decks.get_deck_configs_for_update(deck_id)
        # Retain the current values of options this API does not expose.
        retained = {name: compat.field(current, name) for name in (
            'card_state_customizer', 'new_cards_ignore_review_limit', 'fsrs',
            'apply_all_parent_limits', 'fsrs_health_check')}
        return compat.message(UpdateDeckConfigs, target_deck_id=deck_id, configs=configs, removed_config_ids=remove,
                              mode=0, limits=compat.field(current.current_deck, 'limits'),
                              fsrs_reschedule=reschedule, **retained)

    def deckPresets_create(self, name, cloneFrom=None):
        if any(value['name'] == name for value in self.col.decks.all_config()):
            raise ApiError('conflict', 'Preset already exists.')
        current = self.col.decks.get_deck_configs_for_update(1)
        config = copy.deepcopy(self.preset(cloneFrom) if cloneFrom else current.defaults)
        config.id, config.name = 0, name
        # Updating configs selects the last one: include the previously selected
        # preset last so cloning does not change the Default deck's assignment.
        selected = self.preset({'id': str(current.current_deck.config_id)})
        self.change(self.col.decks.update_deck_configs(self.preset_update_request(1, [config, selected])))
        return self.deckPresets_get({'name': name})

    def deckPresets_update(self, preset, name=None, settings=None, rescheduleFsrs=False):
        config = copy.deepcopy(self.preset(preset))
        if name:
            config.name = name
        native_fields = config.config.DESCRIPTOR.fields_by_name
        for public, value in (settings or {}).items():
            native = PRESET_ENUMS[public][0] if public in PRESET_ENUMS else PRESET_KEYS[public]
            if native not in native_fields:
                raise ApiError('unsupportedCapability', 'This Anki release has no preset setting ' + public + '.')
            if public in PRESET_ENUMS:
                setattr(config.config, native, preset_enum_number(public, value))
            else:
                destination = getattr(config.config, native)
                if isinstance(value, list):
                    destination[:] = value
                else:
                    setattr(config.config, native, value)
        current = self.col.decks.get_deck_configs_for_update(1)
        selected = self.preset({'id': str(current.current_deck.config_id)})
        configs = [config] if selected.id == config.id else [config, selected]
        self.change(self.col.decks.update_deck_configs(self.preset_update_request(1, configs, reschedule=rescheduleFsrs)))
        return self.deckPresets_get({'id': str(config.id)})

    def deckPresets_assign(self, decks, preset, rescheduleFsrs=False):
        config = self.preset(preset)
        def assign(reference):
            deck = self.resolve(reference, 'deck')
            if deck.get('dyn'):
                raise ApiError('invalidState', 'Filtered decks have no preset.')
            changed = deck['conf'] != config.id
            if changed:
                self.change(self.col.decks.update_deck_configs(self.preset_update_request(deck['id'], [config], reschedule=rescheduleFsrs)))
            return {'changed': changed}
        return self.many(decks, assign, True)

    def deckPresets_delete(self, preset, replacement=None):
        config = self.preset(preset)
        if config.id == 1:
            raise ApiError('conflict', 'Cannot delete the Default preset.')
        dependent = [deck for deck in self.decks_list() if deck['presetId'] == str(config.id)]
        if dependent and replacement is None:
            raise ApiError('conflict', 'An in-use preset needs a replacement.')
        if replacement:
            chosen = self.preset(replacement)
            if chosen.id == config.id:
                raise ApiError('conflict', 'Replacement is the preset being deleted.')
            for deck in dependent:
                self.change(self.col.decks.update_deck_configs(self.preset_update_request(int(deck['id']), [chosen])))
        selected = self.preset({'id': str(self.resolve({'id': '1'}, 'deck')['conf'])})
        self.change(self.col.decks.update_deck_configs(self.preset_update_request(1, [selected], [config.id])))
        return {'changed': True}

    def media_filename(self, filename):
        if filename in ('.', '..') or any(char in filename for char in ('/', '\\', '\0')):
            raise ApiError('invalidParams', 'Expected a media basename.')
        return MEDIA_ILLEGAL_CHARACTERS.sub('', unicodedata.normalize('NFC', filename))

    def stored_media_filename(self, filename):
        return compat.media_stored_name(self.media_filename(filename))

    def media_list(self, pattern='*'):
        self.media_filename(pattern)
        return sorted(name for name in os.listdir(self.col.media.dir()) if fnmatch.fnmatchcase(name, pattern))

    def media_get(self, filename):
        filename = self.media_filename(filename)
        path = Path(self.col.media.dir()) / filename
        if not path.is_file():
            raise ApiError('notFound', 'Media file not found.')
        return {'filename': filename, 'data': base64.b64encode(path.read_bytes()).decode('ascii')}

    def media_delete(self, filename):
        filename = self.media_filename(filename)
        if not (Path(self.col.media.dir()) / filename).is_file():
            raise ApiError('notFound', 'Media file not found.')
        self.col.media.trash_files([filename])
        return {'changed': True}

    def media_getDirectory(self):
        return {'path': os.path.abspath(self.col.media.dir())}

    def store_bytes(self, filename, data, collision='rename', skipIfHash=None):
        if collision != 'replace':
            try:
                return self._store_bytes(filename, data, collision, skipIfHash)
            except (OSError,) + compat.backend_errors() as error:
                raise ApiError('ioError', str(error)) from error
        from .media import MediaTransaction
        transaction = MediaTransaction(self)
        try:
            actual = transaction.install(filename, data, skipIfHash, collision)
            transaction.commit()
            return {'filename': actual, 'status': 'skipped' if actual is None else 'stored',
                    'sha256': hashlib.sha256(data).hexdigest()}
        except Exception as error:
            failures = transaction.rollback()
            if isinstance(error, ApiError) and not failures:
                raise
            raise ApiError('ioError', 'Media replacement failed.', {'rollbackFailures': failures}) from error

    def _store_bytes(self, filename, data, collision='rename', skipIfHash=None):
        filename = self.stored_media_filename(filename)
        sha = hashlib.sha256(data).hexdigest()
        if skipIfHash and hashlib.new(skipIfHash['algorithm'], data).hexdigest() == skipIfHash['digest']:
            return {'filename': None, 'status': 'skipped', 'sha256': sha}
        path = Path(self.col.media.dir()) / filename
        if path.exists():
            if collision == 'error':
                raise ApiError('conflict', 'Media filename already exists.')
            if collision == 'replace' and path.read_bytes() != data:
                # Replacement callers journal the original before this native write.
                self.col.media.trash_files([filename])
        actual = self.col.media.write_data(filename, data)
        return {'filename': actual, 'status': 'stored', 'sha256': sha}

    def review_ids(self, cardIds=None, deck=None, includeChildren=False, membership='current', afterId=None, includeManual=True):
        clauses, args = [], []
        if cardIds is not None:
            for id in cardIds:
                self.card(id)
            # Inline validated integers; SQLite before 3.32 allows only 999 parameters.
            clauses.append('cid in (' + ','.join(str(entity_id(id)) for id in cardIds) + ')')
        if deck:
            value = self.resolve(deck, 'deck')
            dids = [value['id']]
            if includeChildren:
                dids.extend(id for _, id in self.col.decks.children(value['id']))
            column = '(case when odid!=0 then odid else did end)' if membership == 'home' else 'did'
            clauses.append('cid in (select id from cards where ' + column + ' in (' + ','.join(str(int(id)) for id in dids) + '))')
        if afterId:
            clauses.append('id>?')
            args.append(entity_id(afterId))
        if not includeManual:
            clauses.append('type not in (4,5)')
        sql = 'select id from revlog' + (' where ' + ' and '.join(clauses) if clauses else '') + ' order by id'
        return self.col.db.list(sql, *args)

    def review_record(self, id):
        row = self.col.db.first('select id,cid,usn,ease,ivl,lastIvl,factor,time,type from revlog where id=?', id)
        if not row:
            return None
        id, cid, usn, ease, ivl, last, factor, elapsed, kind = row
        return {'id': str(id), 'cardId': str(cid), 'answeredAt': timestamp(id / 1000),
                'rating': RATINGS[ease - 1] if 1 <= ease <= 4 else None, 'interval': interval(ivl),
                'previousInterval': interval(last), 'factor': {'encoding': 'unknown', 'value': factor},
                'elapsedMs': elapsed, 'kind': KINDS[kind], 'syncSequence': usn}

    def reviews_list(self, limit=100, cursor=None, **params):
        ids = None if cursor else self.review_ids(**params)
        page = self.page(ids, 'reviews.list', {**params, 'limit': limit, 'cursor': cursor})
        records = (self.review_record(int(id)) for id in page['ids'])
        return {'items': [value for value in records if value], 'nextCursor': page['nextCursor']}

    def reviews_getLatestId(self, **params):
        ids = self.review_ids(**params)
        return {'id': str(ids[-1]) if ids else None}

    def statistics_getToday(self):
        graphs = compat.graphs(self.col, '')
        cutoff = compat.day_cutoff(self.col)
        return {'count': graphs.today.answer_count, 'day': scheduler_day(cutoff).isoformat(), 'dayNumber': self.col.sched.today, 'nextDayAt': timestamp(cutoff)}

    def statistics_getReviewDays(self):
        graphs = compat.graphs(self.col, '')
        today = scheduler_day(compat.day_cutoff(self.col))
        return [{'day': (today + timedelta(days=offset)).isoformat(), 'count': review_total(counts)}
                for offset, counts in sorted(graphs.reviews.count.items(), reverse=True)]

    def statistics_getSummary(self, deck=None):
        query = compat.deck_search(self.col, self.resolve(deck, 'deck')['name']) if deck else ''
        graphs = compat.graphs(self.col, query)
        counts = graphs.card_counts.excluding_inactive
        card_ids = self.col.find_cards(query)
        note_ids = {self.col.get_card(id).nid for id in card_ids}
        review_count = sum(review_total(value) for value in graphs.reviews.count.values())
        times = sum(review_total(value) for value in graphs.reviews.time.values())
        return {'cardCount': len(card_ids), 'noteCount': len(note_ids), 'reviewCount': review_count,
                'reviewTimeMs': times, 'newCount': counts.newCards, 'learningCount': counts.learn + counts.relearn,
                'reviewCardCount': counts.young + counts.mature, 'suspendedCount': counts.suspended}

    def statistics_getHtml(self, deck=None):
        stats = self.col.stats()
        stats.wholeCollection = deck is None
        if deck:
            # Legacy HTML stats binds its deck explicitly; never change selected deck as a read.
            stats.did = self.resolve(deck, 'deck')['id']
        return {'html': stats.report(), 'format': 'legacyReport'}

    def packages_import(self, path):
        if not os.path.isfile(path):
            raise ApiError('notFound', 'Package not found.')
        self.change(compat.import_package(self.col, path))
        return {'completed': True}

    def packages_export(self, deck, path, includeScheduling=False):
        compat.export_package(self.col, path, self.resolve(deck, 'deck')['id'], includeScheduling)
        return {'path': os.path.abspath(path)}

    def advanced_cards_update(self, cardId, patch):
        card = self.card(cardId)
        if any(key in patch for key in ('remainingSteps', 'fsrsMemory')):
            raise ApiError('unsupportedCapability', 'Coupled scheduler state must use native scheduling transitions.')
        if 'customData' in patch and not hasattr(card, 'custom_data'):
            raise ApiError('unsupportedCapability', 'Card custom data requires Anki 2.1.55.')
        mapping = {'intervalDays': 'ivl', 'sm2EasePermille': 'factor', 'repetitions': 'reps', 'lapses': 'lapses', 'customData': 'custom_data'}
        for key, value in patch.items():
            if key == 'customData':
                try:
                    if not isinstance(json.loads(value or '{}'), dict):
                        raise ValueError('Expected object')
                except ValueError as error:
                    raise ApiError('validationFailed', 'Custom data must encode a JSON object.') from error
            if key == 'sm2EasePermille' and not 1300 <= value <= 65535:
                raise ApiError('validationFailed', 'SM-2 ease must be between 1300 and 65535 permille.')
            if key in ('intervalDays', 'repetitions', 'lapses') and value > 2147483647:
                raise ApiError('validationFailed', key + ' exceeds native limits.')
            setattr(card, mapping[key], value)
        import anki.errors
        try:
            changes = compat.update_card(self.col, card)
        except getattr(anki.errors, 'InvalidInput', ()) as error:
            # Anki validates custom data sizes when saving.
            raise ApiError('validationFailed', str(error)) from error
        self.change(changes)
        return self.card_record(self.card(cardId))

    def advanced_reviews_import(self, reviews):
        rows, ids = [], set()
        for review in reviews:
            id = entity_id(review['id'])
            cid = self.card(review['cardId']).id
            if id in ids or self.col.db.scalar('select 1 from revlog where id=?', id):
                raise ApiError('conflict', 'Review ID already exists.')
            ids.add(id)
            def encoded(value):
                amount = value['value']
                if amount > 2147483647:
                    raise ApiError('validationFailed', 'Interval exceeds native limits.')
                return -amount if value['unit'] == 'seconds' else amount
            ease = RATINGS.index(review['rating']) + 1 if review['rating'] else 0
            factor, elapsed = review['factor']['value'], review['elapsedMs']
            if factor > 65535 or elapsed > 2147483647:
                raise ApiError('validationFailed', 'Review metadata exceeds native limits.')
            rows.append((id, cid, -1, ease, encoded(review['interval']), encoded(review['previousInterval']),
                         factor, elapsed, KINDS.index(review['kind'])))
        if rows:
            compat.transact(self.col, lambda: self.col.db.executemany(
                'insert into revlog (id,cid,usn,ease,ivl,lastIvl,factor,time,type) values (?,?,?,?,?,?,?,?,?)', rows))
            self.runtime.full_reset_required = True
            self.runtime.invalidate_predictions()
        return {'changedCount': len(rows)}

    def collection_undo(self):
        status = self.col.undo_status()
        if not status.undo:
            raise ApiError('invalidState', 'Nothing to undo.')
        self.change(self.col.undo())
        return {'label': status.undo, 'changed': True}

    def collection_checkIntegrity(self):
        report, ok = self.col.fix_integrity()
        self.runtime.full_reset_required = True
        return {'problems': [] if ok else [report], 'repaired': bool(ok)}
