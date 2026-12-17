"""Data-only plugins: the host owns both the event projection and the action."""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

CATALOG = Path(__file__).with_name('marketplace')
MAX_BYTES = 16384
ACCOUNT_OPERATIONS = {'clash-egress': 'bind_node', 'gpt-login': 'sign_in', 'account-policy': 'manage_policy'}
FIELDS = {
    'account': {'operation': 'string'},
    'request': {'alias': 'string', 'max_tokens': 'integer', 'message_count': 'integer',
                'tool_count': 'integer', 'stream': 'boolean'},
    'usage': {'alias': 'string', 'account_id': 'string', 'outcome': 'string',
              'count': 'integer', 'incomplete_usage': 'boolean'},
}


def _object(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required),
            'minProperties': 1, 'additionalProperties': False}


def _condition(kind):
    value = {'type': kind}
    if kind == 'string':
        value.update(minLength=1, maxLength=128)
    if kind == 'integer':
        value.update(minimum=0, maximum=2**53 - 1)
    operators = {'const': value, 'enum': {'type': 'array', 'items': value, 'minItems': 1, 'maxItems': 16}}
    if kind == 'integer':
        operators.update({k: value for k in ('minimum', 'maximum', 'exclusiveMinimum', 'exclusiveMaximum')})
    return _object(operators)


# Only these predicates reach the evaluator. No references, patterns or recursive schemas.
_METADATA = {
    'id': {'type': 'string', 'pattern': r'^[a-z][a-z0-9-]{1,62}$'},
    'version': {'type': 'string', 'pattern': r'^(0|[1-9][0-9]{0,5})(\.(0|[1-9][0-9]{0,5})){2}$'},
    'api_version': {'const': '1'},
    'license': {'enum': ['MIT', 'Apache-2.0', 'BSD-2-Clause', 'BSD-3-Clause', 'ISC', 'MPL-2.0', 'GPL-3.0-only', 'GPL-3.0-or-later']},
    **{k: {'type': 'string', 'minLength': 1, 'maxLength': n, 'pattern': r'\S'}
       for k, n in [('name', 80), ('author', 80), ('description', 320)]},
    'hook': {'enum': list(FIELDS)},
    'when': {'type': 'object'},
}
SCHEMA = {
    '$schema': 'https://json-schema.org/draft/2020-12/schema',
    **_object(_METADATA, _METADATA),
    'allOf': [
        {'if': {'properties': {'hook': {'const': hook}}},
         'then': {'properties': {'when': _object({k: _condition(v) for k, v in fields.items()})}}}
        for hook, fields in FIELDS.items()
    ],
}
_VALIDATOR = Draft202012Validator(SCHEMA)


def _validate(validator, data):
    problem = next(validator.iter_errors(data), None)
    if problem:
        path = '.'.join(map(str, problem.path)) or 'root'
        raise ValueError(f'Invalid plugin {path}: {problem.message[:200]}')


def validate(manifest):
    try:
        encoded = json.dumps(manifest, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    except (ValueError, RecursionError) as exc:
        raise ValueError('Plugin must contain valid UTF-8 JSON') from exc
    if len(encoded) > MAX_BYTES:
        raise ValueError('Plugin exceeds 16 KiB')
    _validate(_VALIDATOR, manifest)
    if manifest['hook'] == 'account' or manifest['id'] in ACCOUNT_OPERATIONS:
        operation = ACCOUNT_OPERATIONS.get(manifest['id'])
        if not operation or manifest['hook'] != 'account' or manifest['when'] != {'operation': {'const': operation}}:
            raise ValueError('Account operations are reserved for the matching bundled plugin')
    if any(not manifest[k].isprintable() for k in ('id', 'version', 'name', 'author', 'description')):
        raise ValueError('Plugin metadata must be printable text')
    return encoded.decode()


def read_plugin(path):
    with path.open('rb') as file:
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('Plugin exceeds 16 KiB')
    try:
        manifest = json.loads(raw.decode())
    except (ValueError, RecursionError) as exc:
        raise ValueError('Expected a UTF-8 JSON plugin file') from exc
    validate(manifest)
    return manifest


def catalog():
    items = {}
    for path in sorted(CATALOG.glob('*.json')):
        item = read_plugin(path)
        if item['id'] != path.stem:
            raise ValueError(f'Plugin ID must match {path.name}')
        items[item['id']] = item
    return items


def _version(item):
    return tuple(map(int, item['version'].split('.')))


def listing(store):
    available = catalog()
    with store.db() as db:
        installed = {r['id']: r for r in db.execute('SELECT * FROM plugins ORDER BY id')}
    result = []
    for plugin_id in dict.fromkeys([*available, *installed]):
        row = installed.get(plugin_id)
        latest = available.get(plugin_id)
        current = json.loads(row['manifest']) if row else latest
        source = row['source'] if row else 'catalog'
        upgrade = source == 'catalog' and latest and _version(latest) > _version(current)
        result.append(dict(manifest=current, source=source, installed=bool(row),
                           enabled=bool(row and row['enabled']), update=latest if upgrade else None))
    return result


def install(store, payload):
    available = catalog()
    if set(payload) == {'id'} and isinstance(payload['id'], str):
        item = available.get(payload['id'])
        if not item:
            raise ValueError('Unknown catalog plugin')
        source = 'catalog'
    elif set(payload) == {'manifest'}:
        item = payload['manifest']
        source = 'local'
        if isinstance(item, dict) and item.get('hook') == 'account':
            validate(item)
            if item != available.get(item['id']):
                raise ValueError('Account plugin must exactly match this host catalog; update CliWeave first')
            source = 'catalog'
    else:
        raise ValueError('Specify a catalog id or a local manifest')
    encoded = validate(item)
    if source == 'local' and item['id'] in available:
        raise ValueError('ID reserved by the catalog; choose another plugin ID')
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT * FROM plugins WHERE id=?', (item['id'],)).fetchone()
        if previous:
            if previous['source'] != source or _version(item) <= _version(json.loads(previous['manifest'])):
                raise ValueError('Update requires a newer version from the same source')
            if previous['enabled']:
                raise ValueError('Disable this plugin before updating it')
        elif db.execute('SELECT count(*) FROM plugins').fetchone()[0] >= 128:
            raise ValueError('Uninstall a plugin before exceeding 128 installations')
        db.execute('INSERT OR REPLACE INTO plugins(id,source,manifest,hook) VALUES(?,?,?,?)',
                   (item['id'], source, encoded, item['hook']))
    return {'installed': item['id'], 'enabled': False}


def account_plugins(db):
    active = {row['id'] for row in db.execute(
        "SELECT id FROM plugins WHERE enabled=1 AND source='catalog' AND hook='account'")}
    return {key: key in active for key in ACCOUNT_OPERATIONS}


def require_plugin(db, plugin_id):
    if not account_plugins(db)[plugin_id]:
        raise ValueError(f'Install and enable {plugin_id} in Plugins first')


def configure(store, plugin_id, enabled, version=None):
    if type(enabled) is not bool:
        raise ValueError('enabled must be a boolean')
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT manifest FROM plugins WHERE id=?', (plugin_id,)).fetchone()
        if not row:
            raise ValueError('Plugin is not installed')
        item = json.loads(row['manifest'])
        if version is not None and version != item['version']:
            raise ValueError('Plugin version changed; refresh before continuing')
        if enabled:
            validate(item)
        db.execute('UPDATE plugins SET enabled=? WHERE id=?', (enabled, plugin_id))
    return {'enabled': enabled}


def uninstall(store, plugin_id):
    with store.db() as db:
        if not db.execute('DELETE FROM plugins WHERE id=?', (plugin_id,)).rowcount:
            raise ValueError('Plugin is not installed')
        if plugin_id == 'account-policy':
            db.execute('DELETE FROM account_policies')
    return {'removed': True}


@lru_cache(maxsize=128)
def _predicate(encoded):
    item = json.loads(encoded)
    validate(item)
    return Draft202012Validator({'properties': item['when'], 'required': list(item['when'])})


def simulate(item, event):
    encoded = validate(item)
    fields = FIELDS[item['hook']]
    schema = _object({k: {'type': v} for k, v in fields.items()}, item['when'])
    _validate(Draft202012Validator(schema), event)
    return _predicate(encoded).is_valid(event)


def blocked_by(db, event):
    for row in db.execute("SELECT id,manifest FROM plugins WHERE enabled=1 AND hook='request' ORDER BY id"):
        if _predicate(row['manifest']).is_valid(event):
            return row['id']
    return None


def report(store, plugin_id):
    with store.db() as db:
        plugin = db.execute("SELECT manifest FROM plugins WHERE id=? AND enabled=1 AND hook='usage'", (plugin_id,)).fetchone()
        if not plugin:
            raise ValueError('Enable a usage plugin before running it')
        rule = _predicate(plugin['manifest'])
        data, total = [], 0
        for row in db.execute('SELECT account_id,alias,outcome,count,known_usage_count FROM usage ORDER BY updated DESC,account_id,alias,outcome'):
            event = dict(row)
            event['incomplete_usage'] = event.pop('known_usage_count') < event['count']
            if rule.is_valid(event):
                total += 1
                if len(data) < 100:
                    data.append(event)
    return {'data': data, 'total': total}
