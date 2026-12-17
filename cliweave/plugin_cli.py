"""Developer tools and offline administration for the plugin marketplace."""
import json
from pathlib import Path


def add_commands(commands):
    parser = commands.add_parser('plugin', help='Develop, install and manage declarative plugins')
    parser.add_argument('--home', help='Use the same state directory as serve')
    actions = parser.add_subparsers(dest='action', required=True)
    init = actions.add_parser('init', help='Create ID.json in the current directory')
    init.add_argument('id')
    init.add_argument('--hook', choices=['request', 'usage'], default='request')
    actions.add_parser('schema', help='Print the manifest JSON Schema')
    actions.add_parser('list', help='List catalog and installed plugins')
    for name in ('validate', 'test'):
        sub = actions.add_parser(name, help='Check a plugin file without installing it')
        sub.add_argument('file', type=Path)
        if name == 'test':
            sub.add_argument('event', help='JSON object containing synthetic event fields')
    install = actions.add_parser('install', help='Install or update a disabled plugin by catalog ID or local file')
    install.add_argument('id', nargs='?')
    install.add_argument('--file', type=Path)
    for name in ('enable', 'disable', 'uninstall', 'run'):
        actions.add_parser(name).add_argument('id')


def run(args):
    from . import market
    from .accounts import Store

    action = args.action
    if action == 'schema':
        return market.SCHEMA
    if action == 'init':
        template = 'output-limit' if args.hook == 'request' else 'failed-turns'
        item = market.catalog()[template]
        item.update(id=args.id, author='Your name', name=args.id.replace('-', ' ').title())
        market.validate(item)
        path = Path(args.id + '.json')
        with path.open('x', encoding='utf-8') as output:
            output.write(json.dumps(item, indent=2) + '\n')
        return {'created': str(path)}
    if action in ('validate', 'test'):
        item = market.read_plugin(args.file)
        if action == 'validate':
            return {'valid': True, 'id': item['id'], 'version': item['version']}
        return {'matched': market.simulate(item, json.loads(args.event)), 'hook': item['hook']}
    store = Store(args.home)
    if action == 'list':
        return market.listing(store)
    if action == 'install':
        if bool(args.id) == bool(args.file):
            raise ValueError('Specify a catalog ID or --file PATH, not both')
        return market.install(store, {'manifest': market.read_plugin(args.file)} if args.file else {'id': args.id})
    if action == 'uninstall':
        return market.uninstall(store, args.id)
    if action == 'run':
        return market.report(store, args.id)
    return market.configure(store, args.id, action == 'enable')
