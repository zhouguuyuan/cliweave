"""Declarative plugins: manifests only select host-owned rules or host-owned capability modules."""
from __future__ import annotations

import json
import time
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

CATALOG = Path(__file__).with_name('marketplace')
MAX_BYTES = 16384
FIELDS = {
    'request': {'alias': 'string', 'max_tokens': 'integer', 'message_count': 'integer',
                'tool_count': 'integer', 'stream': 'boolean'},
    'usage': {'alias': 'string', 'account_id': 'string', 'outcome': 'string',
              'count': 'integer', 'incomplete_usage': 'boolean'},
}
# Capability hooks remain host-owned; a manifest can only opt into one fixed host module and never ships code.
CAPABILITIES = {
    'network': 'Account egress nodes',
    'onboarding': 'GPT login machine',
    'account-policy': 'Account policy guard',
}
POLICY_FEATURES = ('auto_reset', 'auth_review')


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
    'hook': {'enum': list(FIELDS) + list(CAPABILITIES)},
}
SCHEMA = {
    '$schema': 'https://json-schema.org/draft/2020-12/schema',
    **_object({**_METADATA, 'when': {'type': 'object'}}, _METADATA),
    'allOf': [
        {'if': {'properties': {'hook': {'const': hook}}, 'required': ['hook']},
         'then': {'properties': {'when': _object({k: _condition(v) for k, v in fields.items()})},
                  'required': ['when']}}
        for hook, fields in FIELDS.items()
    ] + [
        {'if': {'properties': {'hook': {'enum': list(CAPABILITIES)}}, 'required': ['hook']},
         'then': {'not': {'required': ['when']}}}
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
            if previous['hook'] != item['hook']:
                raise ValueError('An update cannot change the plugin hook')
            if previous['enabled']:
                raise ValueError('Disable this plugin before updating it')
        elif db.execute('SELECT count(*) FROM plugins').fetchone()[0] >= 128:
            raise ValueError('Uninstall a plugin before exceeding 128 installations')
        db.execute('INSERT INTO plugins(id,source,manifest,hook) VALUES(?,?,?,?) '
                   'ON CONFLICT(id) DO UPDATE SET manifest=excluded.manifest',
                   (item['id'], source, encoded, item['hook']))
    return {'installed': item['id'], 'enabled': False}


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
            if item['hook'] in CAPABILITIES:
                conflict = db.execute("SELECT id FROM plugins WHERE enabled=1 AND hook=? AND id<>?",
                                      (item['hook'], plugin_id)).fetchone()
                if conflict:
                    raise ValueError(f'Another plugin ({conflict["id"]}) already provides this capability')
        db.execute('UPDATE plugins SET enabled=? WHERE id=?', (enabled, plugin_id))
    return {'enabled': enabled}


def uninstall(store, plugin_id):
    with store.db() as db:
        if not db.execute('DELETE FROM plugins WHERE id=?', (plugin_id,)).rowcount:
            raise ValueError('Plugin is not installed')
    return {'removed': True}


def capability(store, hook):
    """Return the single enabled capability manifest for a host-owned hook, if any."""
    if hook not in CAPABILITIES:
        raise ValueError('Unknown plugin capability')
    with store.db() as db:
        row = db.execute('SELECT manifest FROM plugins WHERE enabled=1 AND hook=? ORDER BY id LIMIT 1',
                         (hook,)).fetchone()
    return json.loads(row['manifest']) if row else None


def _policy_plugin(db, plugin_id):
    row = db.execute('SELECT manifest,hook FROM plugins WHERE id=?', (plugin_id,)).fetchone()
    if not row:
        raise ValueError('Plugin is not installed')
    if row['hook'] != 'account-policy':
        raise ValueError('This plugin does not support per-account deployments')
    return json.loads(row['manifest'])


def deployments(store, plugin_id):
    with store.db() as db:
        _policy_plugin(db, plugin_id)
        rows = db.execute("""SELECT account_id,feature,updated FROM plugin_accounts
            WHERE plugin_id=? AND enabled=1 ORDER BY account_id,feature""", (plugin_id,)).fetchall()
    grouped = {}
    for row in rows:
        item = grouped.setdefault(row['account_id'], {'account_id': row['account_id'], 'features': [],
                                                      'updated': row['updated']})
        item['features'].append(row['feature'])
        item['features'].sort(key=POLICY_FEATURES.index)
        item['updated'] = max(item['updated'], row['updated'])
    return {'plugin_id': plugin_id, 'features': list(POLICY_FEATURES),
            'data': [grouped[key] for key in sorted(grouped)]}


def deploy(store, plugin_id, account_id, features, *, by_hook=None):
    if (not isinstance(features, (list, tuple)) or not features
            or any(not isinstance(value, str) for value in features)
            or len(set(features)) != len(features)
            or set(features) - set(POLICY_FEATURES)):
        raise ValueError('Features must be a non-empty subset of ' + ', '.join(POLICY_FEATURES))
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        if by_hook is not None:
            row = db.execute('SELECT id FROM plugins WHERE hook=? AND enabled=1', (by_hook,)).fetchone()
            if not row:
                raise ValueError(f'No enabled plugin provides {by_hook}')
            plugin_id = row['id']
        _policy_plugin(db, plugin_id)
        account = db.execute('SELECT provider FROM accounts WHERE id=?', (account_id,)).fetchone()
        if not account:
            raise ValueError('Account does not exist')
        if account['provider'] != 'codex':
            raise ValueError('Account policies require a Codex account')
        db.execute('DELETE FROM plugin_accounts WHERE plugin_id=? AND account_id=?', (plugin_id, account_id))
        now = time.time()
        for feature in features:
            db.execute('INSERT INTO plugin_accounts(plugin_id,account_id,feature,enabled,updated) VALUES(?,?,?,?,?)',
                       (plugin_id, account_id, feature, 1, now))
    return {'plugin_id': plugin_id, 'account_id': account_id, 'features': list(features)}


def undeploy(store, plugin_id, account_id):
    with store.db() as db:
        _policy_plugin(db, plugin_id)
        db.execute('DELETE FROM plugin_accounts WHERE plugin_id=? AND account_id=?', (plugin_id, account_id))
    return {'plugin_id': plugin_id, 'account_id': account_id, 'removed': True}


def assign_by_hook(store, hook, account_id, features):
    return deploy(store, None, account_id, features, by_hook=hook)


def deployed(store, plugin_id):
    with store.db() as db:
        rows = db.execute("""SELECT d.account_id,d.feature FROM plugin_accounts d
                          JOIN accounts a ON a.id=d.account_id JOIN plugins p ON p.id=d.plugin_id
                          WHERE d.plugin_id=? AND d.enabled=1 AND p.enabled=1 AND a.enabled=1 AND a.provider='codex'""",
                          (plugin_id,)).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(row['account_id'], set()).add(row['feature'])
    return {account_id: sorted(features) for account_id, features in grouped.items()}


@lru_cache(maxsize=128)
def _predicate(encoded):
    item = json.loads(encoded)
    validate(item)
    return Draft202012Validator({'properties': item['when'], 'required': list(item['when'])})


def simulate(item, event):
    encoded = validate(item)
    if item['hook'] not in FIELDS:
        raise ValueError('Capability plugins do not evaluate request or usage events')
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
