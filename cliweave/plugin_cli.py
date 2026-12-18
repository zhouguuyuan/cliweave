"""Developer tools and offline administration for the plugin marketplace."""
import asyncio
import json
from pathlib import Path

HOOKS = ('request', 'usage', 'network', 'onboarding', 'account-policy')


def _features(value):
    return [item.strip() for item in value.split(',') if item.strip()]


def add_commands(commands):
    parser = commands.add_parser('plugin', help='Develop, install and manage declarative plugins')
    parser.add_argument('--home', help='Use the same state directory as serve')
    actions = parser.add_subparsers(dest='action', required=True)
    init = actions.add_parser('init', help='Create ID.json in the current directory')
    init.add_argument('id')
    init.add_argument('--hook', choices=HOOKS, default='request')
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
    deploy = actions.add_parser('deploy', help='Assign account-policy features to an account')
    deploy.add_argument('id')
    deploy.add_argument('account_id')
    deploy.add_argument('--features', required=True, help='Comma-separated features, e.g. auto_reset,auth_review')
    undeploy = actions.add_parser('undeploy', help='Remove account-policy features from an account')
    undeploy.add_argument('id')
    undeploy.add_argument('account_id')
    actions.add_parser('deployments', help='List per-account deployments for a plugin').add_argument('id')
    assign = actions.add_parser('assign', help='Assign features to an account using the enabled plugin for a hook')
    assign.add_argument('account_id')
    assign.add_argument('--hook', default='account-policy')
    assign.add_argument('--features', required=True, help='Comma-separated features, e.g. auto_reset,auth_review')


def run(args):
    from . import market
    from .accounts import Store

    action = args.action
    if action == 'schema':
        return market.SCHEMA
    if action == 'init':
        if args.hook in market.CAPABILITIES:
            item = {'api_version': '1', 'id': args.id, 'version': '0.1.0',
                    'name': args.id.replace('-', ' ').title(), 'author': 'Your name', 'license': 'MIT',
                    'description': 'Describe what this host-owned capability does.',
                    'hook': args.hook}
        else:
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
    if action == 'deploy':
        return market.deploy(store, args.id, args.account_id, _features(args.features))
    if action == 'undeploy':
        return market.undeploy(store, args.id, args.account_id)
    if action == 'deployments':
        return market.deployments(store, args.id)
    if action == 'assign':
        if args.hook not in market.CAPABILITIES:
            raise ValueError('Unknown plugin hook')
        return market.assign_by_hook(store, args.hook, args.account_id, _features(args.features))
    if action == 'run':
        from . import onboarding, policies
        with store.db() as db:
            row = db.execute('SELECT manifest,enabled FROM plugins WHERE id=?', (args.id,)).fetchone()
        if not row:
            raise ValueError('Plugin is not installed')
        item = json.loads(row['manifest'])
        if not row['enabled']:
            raise ValueError('Enable this plugin before running it')
        if item['hook'] == 'usage':
            return market.report(store, args.id)
        if item['hook'] == 'account-policy':
            return asyncio.run(policies.run_policy(store, args.id))
        if item['hook'] == 'onboarding':
            return asyncio.run(onboarding.login_machine_status())
        if item['hook'] == 'network':
            return {'hook': 'network', 'nodes': len(store.nodes())}
        raise ValueError('This plugin has no runnable action')
    return market.configure(store, args.id, action == 'enable')
