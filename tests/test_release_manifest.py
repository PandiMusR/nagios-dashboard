from contextlib import closing
import io
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

from release_tools.phase_s3 import bundle, generic, operator_tool
from release_tools.phase_s3.common import Layout, ReleaseError, ServiceUncertain, Tree, canonical, digest
from release_tools.phase_s3.generic import ManifestPublisher, generic_selected, package_digest
from release_tools.phase_s3.publisher import Publisher
from release_tools.phase_s3.runtime import process_identity


TREE = {
    'app.py': 'from blueprints import web\nfrom services import poller_db\n',
    'requirements.txt': 'flask\n',
    'blueprints/__init__.py': '',
    'blueprints/web.py': 'from services.config import load\n',
    'services/__init__.py': '',
    'services/config.py': 'import flask\nload = 1\n',
    'services/poller_db.py': 'import sqlite3\n',
    'services/nagios_poller.py': 'from services import poller_db\nfrom services import collector_only\n',
    'services/collector_only.py': 'VALUE = 1\n',
    'services/async_proxy.py': 'from services import proxy_control\nimport aiohttp\n',
    'services/proxy_control.py': 'PORT = 1\n',
    'utils/__init__.py': '',
    'static/css/site.css': 'body { color: black; }\n',
    'templates/index.html': '<p>index</p>\n',
}
LEGACY = {'phase': 'COMMITTED', 'reason': '', 'backups': {}, 'baseline': {},
          'approval': {'schema': 11, 'approval_id': 'b' * 32, 'artifact_sha256': 'c' * 64}}
FLASK = {'name': 'Flask', 'version': __import__('importlib.metadata').metadata.version('flask')}


class FakeServices:
    def __init__(self, running=True):
        self.scope = ('dashboard',)
        self.alive = running
        self.calls = []
        self.fail_starts = 0
        self.fail_health = False
        self.fail_rollback = False
        self.uncertain = False

    def lock_probe(self, path):
        pass

    def preflight(self, approval):
        return {'fixture': True}

    def running(self):
        return self.alive

    def stopped(self):
        return not self.alive

    def recovery_quiescent(self, record):
        return True

    def perform(self, action, spawned, completed):
        spawned(process_identity(os.getpid()))
        self.calls.append((action, tuple(self.scope)))
        if self.uncertain:
            raise ServiceUncertain('fixture uncertainty')
        if action == 'start' and self.fail_starts:
            self.fail_starts -= 1
            completed()
            raise ReleaseError('fixture start failure')
        self.alive = action == 'start'
        completed()

    def validate(self, approval, baseline, rollback=False):
        self.calls.append(('validate-rollback' if rollback else 'validate', tuple(self.scope)))
        if self.fail_rollback if rollback else self.fail_health:
            raise ReleaseError('fixture health failure')


def interrupted_install(layout):
    publisher = ManifestPublisher(layout, FakeServices())
    original = publisher.app.write
    def exit_after_write(name, data, metadata=None, **kwargs):
        original(name, data, metadata, **kwargs)
        os._exit(73)
    publisher.app.write = exit_after_write
    publisher.publish()


@unittest.skipUnless(os.geteuid() == 0, 'runtime inventory requires root-owned fixture files')
class ManifestPublisherTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.root.chmod(0o755)
        for name in ('app', 'control', 'inbox', 'state', 'locks', 'ingress'):
            (self.root / name).mkdir(mode=0o700)
        (self.root / 'app').chmod(0o755)
        self.layout = Layout(*(self.root / n for n in ('app', 'control', 'inbox', 'state', 'locks')),
                             owner=0, upload_owner=0, group=0)
        for name, text in TREE.items():
            self.put(name, text)
        (self.layout.app / 'config').mkdir(mode=0o700)
        (self.layout.app / 'config' / 'nagios_snapshot.db').write_bytes(b'operational data')
        (self.layout.app / 'config.py').write_text('unmanaged = True\n')
        (self.layout.app / 'services' / '__pycache__').mkdir()
        (self.layout.app / 'services' / '__pycache__' / 'x.pyc').write_bytes(b'cache')
        self.layout.state.joinpath('current.json').write_bytes(canonical(dict(LEGACY, schema=1)))
        self.layout.state.joinpath('current.json').chmod(0o600)
        config = self.root / 'operator.json'
        config.write_text(json.dumps({'nodename': os.uname().nodename, 'lan_address': '127.0.0.2',
                                      'probe_user': 'nobody', 'container_image': 'nagios-ldap'}))
        self.settings = operator_tool.Settings(layout=self.layout, ingress=self.root / 'ingress',
                                               config=config, guard='/bin/true', poll=0.05)
        for target, value in ((Publisher, '_journal'), (Publisher, '_matches')):
            original = getattr(target, value)
            def replacement(self_, *args, _original=original, _name=value):
                if _name == '_journal':
                    saved = self_.state.optional('current.json', limit=1 << 20)
                    if saved and json.loads(saved[0]).get('schema') == 1:
                        return json.loads(json.dumps(LEGACY))
                    return _original(self_, *args)
                return None
            patcher = patch.object(target, value, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def put(self, name, text, mode=0o644):
        path = self.layout.app / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.parent.chmod(0o755)
        path.write_bytes(text.encode() if isinstance(text, str) else text)
        path.chmod(mode)

    def build(self, changes, release_id, sequence, dependencies=(), restore=None):
        state = operator_tool.state(self.settings)
        before = {n: (self.layout.app / n).read_bytes() for n in state['inventory'] if n.endswith('.py')}
        after = dict(before)
        encoded = {}
        for name, value in changes.items():
            if value is None:
                after.pop(name, None)
                encoded[name] = None
            else:
                data = value.encode() if isinstance(value, str) else value
                encoded[name] = (data, 0o644)
                if name.endswith('.py'):
                    after[name] = data
        return bundle.assemble(state, encoded, release_id=release_id, sequence=sequence, commit='d' * 40,
                               epoch=1_700_000_000, before_sources=before, after_sources=after,
                               dependencies=list(dependencies), restore=restore)

    def authorize(self, manifest, artifact, expires=3600, approval_id=None):
        manifest_sha = digest(canonical(manifest))
        now = int(time.time())
        approval = {
            'schema': 13, 'approval_id': approval_id or os.urandom(16).hex(), 'manifest_sha256': manifest_sha,
            'package_sha256': package_digest(manifest_sha, manifest['artifact']['sha256'], {}),
            'wheels': {}, 'not_before': now - 5, 'expires_at': now + expires, 'manifest': manifest,
            'validation': {'containers': ['c1'], 'health_timeout': 5, 'freshness_timeout': 5},
        }
        with closing(Tree(self.layout.control, 0, private=True)) as control:
            control.write_json('approval.json', approval)
            control.write_json('maintenance.json', {'approval_id': approval['approval_id'],
                                                    'expires_at': now + expires, 'drained': True,
                                                    'startup_guard_installed': True})
        with closing(Tree(self.layout.inbox, 0, upload=True)) as inbox:
            inbox.write(approval['approval_id'] + '.tar', artifact)
        return approval

    def publish(self, services=None):
        services = services or FakeServices()
        with closing(ManifestPublisher(self.layout, services)) as publisher:
            return publisher.publish(), services

    def release(self, changes, release_id, sequence, **options):
        manifest, artifact = self.build(changes, release_id, sequence, **options)
        self.authorize(manifest, artifact)
        return manifest, self.publish()

    def journal(self):
        return json.loads((self.layout.state / 'current.json').read_bytes())

    def inventory_sha(self):
        return operator_tool.state(self.settings)['inventory_sha256']

    def test_consecutive_releases_and_restore_without_publisher_changes(self):
        css = 'body { color: navy; }\n'
        first, (result, services) = self.release({'static/css/site.css': css}, 'css-navy', 1)
        self.assertEqual(result, 'committed')
        self.assertEqual(first['services'], ['dashboard'])
        self.assertEqual(services.calls[0], ('stop', ('dashboard',)))
        legacy = first['predecessor']
        self.assertEqual(legacy['kind'], 'legacy')
        second, (result, services) = self.release({
            'services/stage_cache.py': 'CACHE = {}\n',
            'services/poller_db.py': 'import sqlite3\nfrom services import stage_cache\n',
        }, 'backend-cache', 2)
        self.assertEqual(result, 'committed')
        self.assertEqual(second['services'], ['collector', 'dashboard'])
        self.assertEqual(second['added'], ['services/stage_cache.py'])
        self.assertEqual(services.calls[0], ('stop', ('collector', 'dashboard')))
        third, (result, _) = self.release({'services/config.py': 'import flask\nload = 2\n'},
                                          'flask-dependency', 3, dependencies=[FLASK])
        self.assertEqual(third['dependencies'], [FLASK])
        self.assertEqual(third['services'], ['dashboard'])
        state = operator_tool.state(self.settings)
        target = next(r for r in state['records'] if r['identity'].get('sequence') == 1)
        restore, (result, services) = self.release({
            'services/stage_cache.py': None,
            'services/poller_db.py': TREE['services/poller_db.py'],
            'services/config.py': TREE['services/config.py'],
        }, 'restore-css-navy', 4, restore=target['identity'])
        self.assertEqual(result, 'committed')
        self.assertEqual(restore['recovery']['kind'], 'restore')
        self.assertEqual(restore['removed'], ['services/stage_cache.py'])
        self.assertEqual(self.inventory_sha(), target['inventory'])
        self.assertFalse((self.layout.app / 'services/stage_cache.py').exists())
        self.assertEqual((self.layout.app / 'config/nagios_snapshot.db').read_bytes(), b'operational data')
        records = sorted(p.name for p in (self.layout.state / 'releases').iterdir())
        self.assertEqual(records, ['0000000001.json', '0000000002.json', '0000000003.json',
                                   '0000000004.json', 'legacy-' + 'b' * 32 + '.json'])
        self.assertEqual(json.loads((self.layout.state / 'sequence.json').read_bytes()), {'last': 4})
        legacy_record = json.loads((self.layout.state / 'releases' / ('legacy-' + 'b' * 32 + '.json')).read_bytes())
        self.assertEqual(legacy_record['dependencies'], [{'name': 'orjson', 'version': '3.13.0'}])
        with closing(ManifestPublisher(self.layout, FakeServices())) as publisher:
            self.assertTrue(publisher.startup_allowed())

    def test_restore_must_reproduce_recorded_inventory_and_dependencies(self):
        self.release({'services/config.py': 'import flask\nload = 2\n'}, 'flask-dependency', 1,
                     dependencies=[FLASK])
        state = operator_tool.state(self.settings)
        record = next(r for r in state['records'] if r['identity'].get('sequence') == 1)
        self.release({'static/css/site.css': 'a{}\n'}, 'css', 2, dependencies=[FLASK])
        with self.assertRaisesRegex(ReleaseError, 'carry the dependencies'):
            self.build({'static/css/site.css': TREE['static/css/site.css']}, 'restore', 3,
                       restore=record['identity'])
        with self.assertRaisesRegex(ReleaseError, 'recorded runtime inventory'):
            self.build({'static/css/site.css': 'other{}\n'}, 'restore', 3, dependencies=[FLASK],
                       restore=record['identity'])

    def test_service_scope_follows_runtime_imports(self):
        cases = {
            'services/config.py': ['dashboard'],
            'services/poller_db.py': ['collector', 'dashboard'],
            'services/collector_only.py': ['collector'],
            'templates/index.html': ['dashboard'],
            'utils/__init__.py': ['dashboard'],
        }
        for name, expected in cases.items():
            manifest, _ = self.build({name: (self.layout.app / name).read_text() + '\n# change\n'
                                      if name.endswith('.py') else '<p>changed</p>\n'}, 'scope-test', 1)
            self.assertEqual(manifest['services'], expected, name)
        with self.assertRaisesRegex(ReleaseError, 'proxy'):
            self.build({'services/proxy_control.py': 'PORT = 2\n'}, 'proxy', 1)

    def test_declared_scope_must_match_runtime(self):
        manifest, artifact = self.build({'services/collector_only.py': 'VALUE = 2\n'}, 'collector', 1)
        manifest['services'] = ['dashboard']
        self.authorize(manifest, artifact)
        with self.assertRaisesRegex(ReleaseError, 'service scope'):
            self.publish()
        self.assertEqual(self.journal()['schema'], 1)

    def test_unauthorized_paths_are_refused(self):
        for name in ('config/settings.json', 'services/async_proxy.py', 'blueprints/intensive.py',
                     'nagiosDashboard/app.py', '../escape.py', 'services/run.sh', 'config.py',
                     'services/__pycache__/x.py', 'static/a/../b.css', '/etc/passwd'):
            with self.assertRaises(ReleaseError, msg=name):
                self.build({name: 'x\n'}, 'bad-path', 1)
        manifest, _ = self.build({'static/css/site.css': 'x{}\n'}, 'css', 1)
        manifest['files']['config/secret_key'] = manifest['files'].pop('static/css/site.css')
        with self.assertRaises(ReleaseError):
            generic.manifest_document(manifest)

    def test_artifact_cannot_expand_or_alter_the_manifest(self):
        manifest, artifact = self.build({'static/css/site.css': 'x{}\n'}, 'css', 1)
        def tar(members):
            buffer = io.BytesIO()
            with tarfile.open(fileobj=buffer, mode='w', format=tarfile.USTAR_FORMAT) as archive:
                for member, data in members:
                    archive.addfile(member, io.BytesIO(data) if data is not None else None)
            return buffer.getvalue()
        def member(name, data=b'x{}\n', kind=tarfile.REGTYPE, mode=0o644, uid=0):
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.uid, info.size = kind, mode, uid, len(data) if kind == tarfile.REGTYPE else 0
            if kind == tarfile.SYMTYPE:
                info.linkname = '/etc/passwd'
            return info, data if kind == tarfile.REGTYPE else None
        variants = [
            [member('static/css/site.css'), member('static/css/site.css')],
            [member('static/css/site.css'), member('static/css/extra.css')],
            [member('static/css/site.css', kind=tarfile.SYMTYPE)],
            [member('static/css/site.css', mode=0o4755)],
            [member('static/css/site.css', uid=1001)],
            [member('static/css/site.css', b'y{}\n')],
            [],
        ]
        for members in variants:
            data = tar(members)
            altered = json.loads(json.dumps(manifest))
            altered['artifact'] = {'sha256': digest(data), 'size': max(len(data), 1)}
            with self.assertRaises(ReleaseError):
                generic.artifact_members(data, altered)
        with self.assertRaisesRegex(ReleaseError, 'integrity'):
            generic.artifact_members(artifact[:-1] + b'\1', manifest)
        approval = self.authorize(manifest, artifact)
        approval['manifest']['files']['static/css/site.css']['after']['mode'] = 0o755
        with self.assertRaisesRegex(ReleaseError, 'bound to this manifest'):
            generic.approval_document(approval)

    def test_tampered_upload_and_drift_and_expiry_are_refused(self):
        manifest, artifact = self.build({'static/css/site.css': 'x{}\n'}, 'css', 1)
        approval = self.authorize(manifest, artifact)
        (self.layout.inbox / (approval['approval_id'] + '.tar')).write_bytes(artifact.replace(b'x{}', b'y{}'))
        with self.assertRaisesRegex(ReleaseError, 'integrity'):
            self.publish()
        self.authorize(manifest, artifact)
        self.put('templates/index.html', '<p>hotfix</p>\n')
        with self.assertRaisesRegex(ReleaseError, 'drift'):
            self.publish()
        self.put('templates/index.html', TREE['templates/index.html'])
        self.put('services/extra.py', 'X = 1\n')
        with self.assertRaisesRegex(ReleaseError, 'drift'):
            self.publish()
        (self.layout.app / 'services/extra.py').unlink()
        self.authorize(manifest, artifact, expires=-1)
        with self.assertRaises(ReleaseError):
            self.publish()
        self.assertEqual(self.journal()['schema'], 1)

    def test_inventory_rejects_links_and_special_files(self):
        os.symlink('/etc/passwd', self.layout.app / 'services' / 'link.py')
        with self.assertRaisesRegex(ReleaseError, 'unmanaged file'):
            operator_tool.state(self.settings)
        (self.layout.app / 'services' / 'link.py').unlink()
        os.link(self.layout.app / 'services/config.py', self.root / 'hardlink')
        with self.assertRaisesRegex(ReleaseError, 'metadata'):
            operator_tool.state(self.settings)
        (self.root / 'hardlink').unlink()
        os.chmod(self.layout.app / 'services/config.py', 0o666)
        with self.assertRaisesRegex(ReleaseError, 'metadata'):
            operator_tool.state(self.settings)
        os.chmod(self.layout.app / 'services/config.py', 0o644)
        state = operator_tool.state(self.settings)
        self.assertNotIn('config.py', state['inventory'])
        self.assertFalse(any('__pycache__' in n or n.startswith('config/') for n in state['inventory']))

    def test_missing_dependency_is_refused_before_any_change(self):
        manifest, artifact = self.build({'services/config.py': 'import flask\nload = 3\n'}, 'dep', 1,
                                        dependencies=[{'name': 'Flask', 'version': '0.0.1'}])
        self.authorize(manifest, artifact)
        with self.assertRaisesRegex(ReleaseError, 'version differs'):
            self.publish()
        self.assertEqual(self.journal()['schema'], 1)

    def test_sequence_and_predecessor_are_enforced(self):
        manifest, _ = self.release({'static/css/site.css': 'a{}\n'}, 'css-a', 5)
        stale, artifact = self.build({'static/css/site.css': 'b{}\n'}, 'css-b', 6)
        self.release({'static/css/site.css': 'c{}\n'}, 'css-c', 7)
        self.authorize(stale, artifact)
        with self.assertRaisesRegex(ReleaseError, 'predecessor'):
            self.publish()
        with self.assertRaisesRegex(ReleaseError, 'sequence must increase'):
            self.build({'static/css/site.css': 'd{}\n'}, 'css-d', 6)
        failing, artifact = self.build({'static/css/site.css': 'e{}\n'}, 'css-e', 8)
        self.authorize(failing, artifact)
        services = FakeServices()
        services.fail_health = True
        with self.assertRaisesRegex(ReleaseError, 'rolled back'):
            self.publish(services)
        reused, artifact = self.build({'static/css/site.css': 'f{}\n'}, 'css-f', 8)
        self.authorize(reused, artifact)
        with self.assertRaisesRegex(ReleaseError, 'already used'):
            self.publish()
        self.release({'static/css/site.css': 'g{}\n'}, 'css-g', 9)
        self.assertEqual(self.journal()['phase'], 'COMMITTED')

    def test_startup_and_health_failures_roll_back(self):
        for sequence, attribute in ((1, 'fail_starts'), (3, 'fail_health')):
            before = self.inventory_sha()
            manifest, artifact = self.build({'services/poller_db.py': f'import sqlite3\nX = {sequence}\n'},
                                            'fail', sequence)
            self.authorize(manifest, artifact)
            services = FakeServices()
            setattr(services, attribute, 1 if attribute == 'fail_starts' else True)
            with self.assertRaisesRegex(ReleaseError, 'rolled back'):
                self.publish(services)
            self.assertEqual(self.journal()['phase'], 'ROLLED_BACK')
            self.assertEqual(self.inventory_sha(), before)
            self.assertIn(('validate-rollback', ('collector', 'dashboard')), services.calls)
            self.release({'static/css/site.css': f'ok{sequence}{{}}\n'}, 'after-rollback', sequence + 1)
            self.assertEqual(self.journal()['phase'], 'COMMITTED')

    def test_failed_recovery_requires_manual_intervention(self):
        manifest, artifact = self.build({'services/config.py': 'import flask\nload = 9\n'}, 'fail', 1)
        self.authorize(manifest, artifact)
        services = FakeServices()
        services.fail_health = True
        services.fail_rollback = True
        with self.assertRaisesRegex(ReleaseError, 'operator intervention'):
            self.publish(services)
        self.assertEqual(self.journal()['phase'], 'MANUAL_INTERVENTION')
        with closing(ManifestPublisher(self.layout, FakeServices())) as publisher:
            self.assertFalse(publisher.startup_allowed())
        with self.assertRaises(ReleaseError):
            operator_tool.state(self.settings)

    def test_uncertain_controller_is_manual(self):
        manifest, artifact = self.build({'services/config.py': 'import flask\nload = 9\n'}, 'fail', 1)
        self.authorize(manifest, artifact)
        services = FakeServices()
        services.uncertain = True
        with self.assertRaisesRegex(ReleaseError, 'uncertain'):
            self.publish(services)
        self.assertEqual(self.journal()['reason'], 'service_operation_unresolved')

    def test_interrupted_install_rolls_back_on_next_invocation(self):
        before = self.inventory_sha()
        manifest, artifact = self.build({'services/config.py': 'import flask\nload = 5\n',
                                         'templates/index.html': '<p>new</p>\n'}, 'interrupted', 1)
        self.authorize(manifest, artifact)
        process = multiprocessing.get_context('fork').Process(target=interrupted_install, args=(self.layout,))
        process.start()
        process.join(20)
        self.assertEqual(process.exitcode, 73)
        self.assertEqual(self.journal()['phase'], 'INSTALLING')
        with closing(ManifestPublisher(self.layout, FakeServices())) as publisher:
            self.assertFalse(publisher.startup_allowed())
        with self.assertRaisesRegex(ReleaseError, 'rolled back'):
            self.publish(FakeServices(running=False))
        self.assertEqual(self.journal()['phase'], 'ROLLED_BACK')
        self.assertEqual(self.inventory_sha(), before)

    def test_routing_prefers_legacy_until_schema_13_is_approved(self):
        self.assertFalse(generic_selected(self.layout))
        self.assertFalse(generic_selected(self.layout, guard=True))
        manifest, artifact = self.build({'static/css/site.css': 'x{}\n'}, 'css', 1)
        self.authorize(manifest, artifact)
        self.assertTrue(generic_selected(self.layout))
        self.assertFalse(generic_selected(self.layout, guard=True))
        self.publish()
        self.assertTrue(generic_selected(self.layout, guard=True))
        (self.layout.control / 'approval.json').write_text('{"schema": 11}')
        self.assertTrue(generic_selected(self.layout))

    def test_bundle_binding_and_approval(self):
        manifest, artifact = self.build({'static/css/site.css': 'x{}\n'}, 'css', 1)
        output = self.root / 'bundle'
        package = bundle.write_bundle(output, manifest, artifact, [], bundle.describe(manifest))
        loaded = operator_tool.load_bundle(output)
        self.assertEqual(loaded['package_sha256'], package['package_sha256'])
        with open('/dev/null') as stream:
            with self.assertRaisesRegex(ReleaseError, 'interactive'):
                operator_tool.approve(self.settings, output, 30, stdin=stream, stdout=stream)
        master, slave = os.openpty()
        os.write(master, (package['package_sha256'][:12] + '\n').encode())
        with os.fdopen(slave, 'r') as stdin, os.fdopen(os.dup(slave), 'w') as stdout:
            approval = operator_tool.approve(self.settings, output, 30, stdin=stdin, stdout=stdout,
                                             container_list=['c1'])
        os.close(master)
        self.assertEqual(approval['package_sha256'], package['package_sha256'])
        self.assertLessEqual(approval['expires_at'] - approval['not_before'], 1800)
        self.assertEqual(operator_tool.active_approval(self.settings, loaded)['approval_id'],
                         approval['approval_id'])
        (output / 'application.tar').write_bytes(artifact + b'\0' * 512)
        with self.assertRaisesRegex(ReleaseError, 'artifact digest'):
            operator_tool.load_bundle(output)

    def test_hold_is_released_only_when_safe(self):
        self.release({'static/css/site.css': 'x{}\n'}, 'css', 1)
        attempt = self.settings.ingress / ('e' * 32)
        attempt.mkdir(mode=0o700)
        child = subprocess.Popen(['sleep', '30'])
        identity = process_identity(child.pid)
        operator_tool.write_private(attempt / 'meta.json', {'approval_id': 'e' * 32,
                                    'deadline': time.time() + 600, 'driver': identity})
        removed = []
        with patch.object(operator_tool, 'remove_chains', lambda: removed.append(True)), \
                patch.object(operator_tool, 'ruleset', lambda v: []), \
                patch.object(operator_tool, 'chains', lambda v: []), \
                patch.object(operator_tool, 'health', lambda *a, **k: None):
            self.assertEqual(operator_tool.evaluate(self.settings, attempt, log=lambda x: None), 'held')
            child.kill()
            child.wait()
            with closing(Tree(self.layout.state, 0, private=True)) as state:
                with state.lock('publisher.lock'):
                    with self.assertRaisesRegex(operator_tool.NotSafe, 'running'):
                        operator_tool.evaluate(self.settings, attempt, log=lambda x: None)
            self.assertEqual(removed, [])
            with patch.object(operator_tool, 'guard_passes', lambda s: False):
                with self.assertRaisesRegex(operator_tool.NotSafe, 'guard'):
                    operator_tool.evaluate(self.settings, attempt, log=lambda x: None)
            self.assertEqual(operator_tool.evaluate(self.settings, attempt, log=lambda x: None), 'removed')
            self.assertEqual(removed, [True])
            self.assertTrue((attempt / 'hold.removed').exists())
            second = self.settings.ingress / ('f' * 32)
            second.mkdir(mode=0o700)
            operator_tool.write_private(second / 'meta.json', {'approval_id': 'f' * 32,
                                        'deadline': time.time() - 1, 'driver': process_identity(os.getpid())})
            operator_tool.sweep(self.settings, log=lambda x: None)
            self.assertTrue((second / 'hold.removed').exists())

    def test_hold_is_retained_during_manual_intervention(self):
        manifest, artifact = self.build({'services/config.py': 'import flask\nload = 9\n'}, 'fail', 1)
        self.authorize(manifest, artifact)
        services = FakeServices()
        services.fail_health = services.fail_rollback = True
        with self.assertRaises(ReleaseError):
            self.publish(services)
        attempt = self.settings.ingress / ('e' * 32)
        attempt.mkdir(mode=0o700)
        operator_tool.write_private(attempt / 'meta.json', {'approval_id': 'e' * 32,
                                    'deadline': time.time() - 1, 'driver': process_identity(os.getpid())})
        operator_tool.write_private(attempt / 'cleanup.request', {})
        with patch.object(operator_tool, 'remove_chains', lambda: self.fail('hold removed')), \
                patch.object(operator_tool, 'health', lambda *a, **k: None):
            with self.assertRaisesRegex(operator_tool.NotSafe, 'MANUAL_INTERVENTION'):
                operator_tool.evaluate(self.settings, attempt, log=lambda x: None)
        self.assertFalse((attempt / 'hold.removed').exists())


if __name__ == '__main__':
    unittest.main()
