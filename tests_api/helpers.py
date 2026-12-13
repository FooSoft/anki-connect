"""Assertion helpers shared by the native test modules."""
import functools
from pathlib import Path
import tempfile

import pytest
try:
    from anki.collection import Collection
except ImportError:  # Anki before 2.1.28 opens collections through anki.storage.
    from anki.storage import Collection
from plugin.contract import SCHEMA
from plugin.protocol import Dispatcher
from plugin.schema import validator as schema_validator


def call(service, method, **params):
    dispatcher = Dispatcher(service.runtime)
    reason = service.runtime.capability_reason(method, service.col)
    if reason:
        pytest.skip(method + ' is unavailable on this Anki release: ' + reason)
    value = service.execute(method, dispatcher.params(method, params))
    validator = schema_validator({**SCHEMA, 'oneOf': [SCHEMA['x-methods'][method].get('operationResult', SCHEMA['x-methods'][method]['result'])]})
    errors = list(validator.iter_errors(value))
    if errors:
        leaves = errors[0].context or errors
        pytest.fail('; '.join(str(list(error.path)) + ': ' + error.message for error in leaves))
    return value


@functools.lru_cache(maxsize=None)
def native_media_name(name):
    """The name this Anki release gives a new media file, probed in a scratch collection."""
    with tempfile.TemporaryDirectory() as folder:
        col = Collection(str(Path(folder) / 'collection.anki2'))
        try:
            return col.media.write_data(name, b'probe')
        finally:
            col.close()
