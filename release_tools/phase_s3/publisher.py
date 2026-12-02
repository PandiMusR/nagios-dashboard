import ast
from contextlib import ExitStack
from importlib.metadata import PackageNotFoundError, version
import io
import os
import re
import secrets
import sys
import tarfile
import time

from .cohorts import (
    ADAPTIVE_ARTIFACT, ADAPTIVE_COMMIT, ADAPTIVE_FILES, ADAPTIVE_NAME, V11_BASELINE,
    PR2_ARTIFACT, PR2_BASELINE, PR2_COMMIT, TOPOLOGY_COMMIT, TOPOLOGY_NAME,
    SIDEBAR_ARTIFACT, SIDEBAR_BEFORE, SIDEBAR_COMMIT, SIDEBAR_NAME, SIDEBAR_TOPOLOGY_BASELINE,
    SIDEBAR_BASELINE, TOPOLOGY_ARTIFACT, TOPOLOGY_NEW, V11_ARTIFACT, V11_COMMIT, V11_FILES,
    V11_NAME, ADAPTIVE_PAYLOAD, S3_ARTIFACT, S3_BEFORE, S3_COMMIT, S3_NAME, S3_SCHEMA,
    S3_PAYLOAD, S5_ARTIFACT, S5_BEFORE, S5_COMMIT, S5_NAME, S5_PAYLOAD, S5_SCHEMA,
    HISTORY_ARTIFACT, HISTORY_BEFORE, HISTORY_COMMIT, HISTORY_DECODER, HISTORY_NAME, HISTORY_SCHEMA,
    approval_files, file_limit, file_mode,
)
from .common import (
    COHORT, MAX_ARTIFACT, Layout, ReleaseError, ServiceUncertain, Tree,
    canonical, digest, exact_keys, hex_string, integer, verify_absolute_ancestors,
)
from .runtime import controller_ancestor, process_identity


TERMINAL = {'COMMITTED', 'ROLLED_BACK', 'ABORTED', 'MANUAL_INTERVENTION'}
START_TARGET = {'INSTALLED', 'VERIFYING', 'COMMITTED'}
START_BEFORE = {'ROLLBACK_READY', 'ROLLED_BACK', 'ABORTED'}
PHASES = TERMINAL | START_TARGET | START_BEFORE | {
    'READY', 'STOPPING', 'STOPPED', 'INSTALLING', 'ROLLBACK_STOPPING', 'ROLLING_BACK',
}


def approval_document(value, now=None):
    schema = value.get('schema') if isinstance(value, dict) else None
    if type(schema) is not int or schema not in (1, 2, 4, 5, 6, S3_SCHEMA, S5_SCHEMA, HISTORY_SCHEMA):
        raise ReleaseError('unsupported approval schema')
    keys = {'schema', 'approval_id', 'commit', 'not_before', 'expires_at',
            'artifact_sha256', 'artifact_size', 'files', 'validation'}
    if schema in (2, 4, 5, 6, S3_SCHEMA, S5_SCHEMA, HISTORY_SCHEMA):
        keys.add('cohort')
    exact_keys(value, keys)
    if schema == 2 and (value['cohort'], value['commit']) != (TOPOLOGY_NAME, TOPOLOGY_COMMIT):
        raise ReleaseError('unsupported topology cohort or immutable commit')
    if schema == 4 and (value['cohort'], value['commit'], value['artifact_sha256']) != (
            SIDEBAR_NAME, SIDEBAR_COMMIT, SIDEBAR_ARTIFACT):
        raise ReleaseError('unsupported sidebar release commit or artifact')
    if schema == 5 and (value['cohort'], value['commit'], value['artifact_sha256']) != (
            V11_NAME, V11_COMMIT, V11_ARTIFACT):
        raise ReleaseError('unsupported topology v1.1 commit or artifact')
    if schema == 6 and (value['cohort'], value['commit'], value['artifact_sha256']) != (
            ADAPTIVE_NAME, ADAPTIVE_COMMIT, ADAPTIVE_ARTIFACT):
        raise ReleaseError('unsupported adaptive topology commit or artifact')
    if schema == S3_SCHEMA and (value['cohort'], value['commit'], value['artifact_sha256']) != (
            S3_NAME, S3_COMMIT, S3_ARTIFACT):
        raise ReleaseError('unsupported scalability commit or artifact')
    if schema == S5_SCHEMA and (value['cohort'], value['commit'], value['artifact_sha256']) != (
            S5_NAME, S5_COMMIT, S5_ARTIFACT):
        raise ReleaseError('unsupported observability commit or artifact')
    if schema == HISTORY_SCHEMA and (value['cohort'], value['commit'], value['artifact_sha256']) != (
            HISTORY_NAME, HISTORY_COMMIT, HISTORY_ARTIFACT):
        raise ReleaseError('unsupported Stage History commit or artifact')
    hex_string(value['approval_id'], 32)
    hex_string(value['commit'], 40)
    hex_string(value['artifact_sha256'], 64)
    integer(value['artifact_size'], 1, MAX_ARTIFACT)
    integer(value['not_before'], 0, 2**53)
    integer(value['expires_at'], value['not_before'] + 1, 2**53)
    if now is not None and not value['not_before'] <= now < value['expires_at']:
        raise ReleaseError('approval is outside its execution window')
    exact_keys(value['files'], approval_files(value))
    for name, entry in value['files'].items():
        exact_keys(entry, {'sha256', 'size', 'uid', 'gid', 'mode', 'before'})
        hex_string(entry['sha256'], 64)
        limit = file_limit(name)
        integer(entry['size'], 1, limit)
        if any(type(entry[k]) is not int for k in ('uid', 'gid', 'mode')):
            raise ReleaseError('invalid target metadata')
        if (entry['uid'], entry['gid'], entry['mode']) != (0, 0, file_mode(name)):
            raise ReleaseError('target metadata is not approved for this cohort')
        before = entry['before']
        if schema in (S3_SCHEMA, S5_SCHEMA, HISTORY_SCHEMA):
            pin = {S3_SCHEMA: S3_BEFORE, S5_SCHEMA: S5_BEFORE, HISTORY_SCHEMA: HISTORY_BEFORE}[schema][name]
            expected = dict(sha256=pin[0], size=pin[1]) if pin else None
            if before != expected:
                raise ReleaseError('unapproved pinned release baseline entry')
        if schema == 2 and (before is None) != (name in TOPOLOGY_NEW):
            raise ReleaseError('unexpected topology baseline file presence')
        if schema == 6:
            sha256, size = V11_BASELINE[name]
            if before != dict(sha256=sha256, size=size):
                raise ReleaseError('unapproved adaptive topology baseline')
        if schema == 5:
            sha256, size = SIDEBAR_TOPOLOGY_BASELINE[name]
            if before != dict(sha256=sha256, size=size):
                raise ReleaseError('unapproved topology v1.1 baseline')
        if schema == 4:
            pinned = SIDEBAR_BEFORE[name]
            expected = None if pinned is None else dict(sha256=pinned[0], size=pinned[1])
            if before != expected:
                raise ReleaseError('unapproved sidebar baseline')
        if before is None:
            if schema == 1 and name != 'services/host_config.py':
                raise ReleaseError('required baseline file may not be absent')
        else:
            exact_keys(before, {'sha256', 'size'})
            hex_string(before['sha256'], 64)
            integer(before['size'], 1, limit)
    validation = value['validation']
    exact_keys(validation, {'containers', 'health_timeout', 'freshness_timeout'})
    containers = validation['containers']
    if (not isinstance(containers, list) or not 1 <= len(containers) <= 128
            or any(not isinstance(x, str) or re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', x)
                   is None for x in containers) or len(set(containers)) != len(containers)):
        raise ReleaseError('invalid approved container inventory')
    integer(validation['health_timeout'], 1, 30)
    integer(validation['freshness_timeout'], 1, 180)
    return value


def artifact_files(data, approval):
    if len(data) != approval['artifact_size'] or digest(data) != approval['artifact_sha256']:
        raise ReleaseError('artifact integrity mismatch')
    files = {}
    names = approval_files(approval)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:', ignore_zeros=True) as archive:
            for member in archive:
                if (member.name not in names or member.name in files or not member.isreg()
                        or member.size != approval['files'][member.name]['size']
                        or member.size > file_limit(member.name)):
                    raise ReleaseError('invalid archive member')
                if approval['schema'] in (S3_SCHEMA, S5_SCHEMA, HISTORY_SCHEMA) and (member.uid, member.gid, member.mode) != (
                        0, 0, file_mode(member.name)):
                    raise ReleaseError('invalid pinned release archive metadata')
                handle = archive.extractfile(member)
                if handle is None:
                    raise ReleaseError('unreadable archive member')
                with handle:
                    content = handle.read(file_limit(member.name) + 1)
                if digest(content) != approval['files'][member.name]['sha256']:
                    raise ReleaseError('member integrity mismatch')
                if member.name.endswith('.py'):
                    ast.parse(content, filename=member.name)
                files[member.name] = content
    except (tarfile.TarError, SyntaxError, UnicodeError, ValueError) as exc:
        raise ReleaseError('invalid artifact format or Python syntax') from exc
    if set(files) != set(names):
        raise ReleaseError('incomplete artifact')
    return files


class Publisher:
    def __init__(self, layout, services, clock=time.time):
        self.layout = layout
        self.services = services
        self.clock = clock
        self.stack = ExitStack()
        try:
            self.app = self._tree(layout.app)
            self.control = self._tree(layout.control, private=True)
            self.state = self._tree(layout.state, private=True)
            self.inbox = self._tree(layout.inbox, upload=True)
            self.locks = self._tree(layout.locks, private=True)
            for name in COHORT:
                with self.app.parent(name):
                    pass
        except BaseException:
            self.stack.close()
            raise

    def _tree(self, path, **options):
        tree = Tree(path, self.layout.owner, **options)
        self.stack.callback(tree.close)
        return tree

    def close(self):
        self.stack.close()

    def _current(self, name):
        value = self.app.optional(name, limit=file_limit(name), private=False)
        if value is not None:
            data, metadata = value
            if (metadata['uid'], metadata['gid'], metadata['mode']) != (
                    self.layout.owner, self.layout.group, file_mode(name)):
                raise ReleaseError('unexpected production code metadata')
            return {'sha256': digest(data), 'size': len(data)}, metadata, data
        return None

    def _history_dependency(self):
        try:
            installed = version('orjson')
        except PackageNotFoundError as exc:
            raise ReleaseError('approved Stage History decoder is missing') from exc
        if installed != HISTORY_DECODER:
            raise ReleaseError('Stage History decoder version differs from approval')

    def _matches(self, approval, target):
        self._prerequisites(approval)
        if target and approval['schema'] == HISTORY_SCHEMA:
            self._history_dependency()
        for name in approval_files(approval):
            current = self._current(name)
            expected = approval['files'][name] if target else approval['files'][name]['before']
            actual = current[0] if current else None
            expected_hash = None if expected is None else {k: expected[k] for k in ('sha256', 'size')}
            if actual != expected_hash:
                raise ReleaseError('production checksum baseline mismatch')

    def _prerequisites(self, approval):
        if approval['schema'] in (S3_SCHEMA, S5_SCHEMA, HISTORY_SCHEMA):
            required = {**PR2_BASELINE, **SIDEBAR_TOPOLOGY_BASELINE, **SIDEBAR_BASELINE,
                        **V11_BASELINE, **ADAPTIVE_PAYLOAD}
            superseded = S3_BEFORE
            if approval['schema'] in (S5_SCHEMA, HISTORY_SCHEMA):
                required.update(S3_PAYLOAD)
                superseded = S5_BEFORE
            if approval['schema'] == HISTORY_SCHEMA:
                required.update(S5_PAYLOAD)
                superseded = ()
            for name, (sha256, size) in required.items():
                if name in superseded:
                    continue
                current = self._current(name)
                if current is None or current[0] != {'sha256': sha256, 'size': size}:
                    raise ReleaseError('an earlier released file differs from its pinned baseline')
            return
        if approval['schema'] in (2, 4, 5, 6):
            required = dict(PR2_BASELINE)
            if approval['schema'] == 4:
                required.update(SIDEBAR_TOPOLOGY_BASELINE)
            if approval['schema'] in (5, 6):
                required.update(SIDEBAR_BASELINE)
                required.update({name: fingerprint for name, fingerprint in SIDEBAR_TOPOLOGY_BASELINE.items()
                                 if name not in V11_FILES})
            if approval['schema'] == 6:
                required.update({name: fingerprint for name, fingerprint in V11_BASELINE.items()
                                 if name not in ADAPTIVE_FILES})
            for name, (sha256, size) in required.items():
                current = self._current(name)
                if current is None or current[0] != {'sha256': sha256, 'size': size}:
                    raise ReleaseError('an earlier released file differs from its pinned baseline')

    def _transition(self, approval, journal):
        previous = journal['approval'] if journal else None
        if approval['schema'] == HISTORY_SCHEMA:
            self._history_dependency()
            if previous and previous['schema'] == HISTORY_SCHEMA and journal['phase'] in ('ROLLED_BACK', 'ABORTED'):
                self._matches(previous, False)
                return
            if (previous is None or journal['phase'] != 'COMMITTED'
                    or (previous['schema'], previous.get('cohort'), previous['commit'], previous['artifact_sha256'])
                    != (S5_SCHEMA, S5_NAME, S5_COMMIT, S5_ARTIFACT)):
                raise ReleaseError('Stage History publication requires the committed schema 9 baseline')
            self._matches(previous, True)
            return
        if previous and previous['schema'] == HISTORY_SCHEMA:
            raise ReleaseError('older cohorts cannot replace Stage History release state')
        if approval['schema'] == S5_SCHEMA:
            if previous and previous['schema'] == S5_SCHEMA and journal['phase'] in ('ROLLED_BACK', 'ABORTED'):
                self._matches(previous, False)
                return
            if (previous is None or journal['phase'] != 'COMMITTED'
                    or (previous['schema'], previous.get('cohort'), previous['commit'], previous['artifact_sha256'])
                    != (S3_SCHEMA, S3_NAME, S3_COMMIT, S3_ARTIFACT)):
                raise ReleaseError('observability publication requires the committed schema 8 baseline')
            self._matches(previous, True)
            return
        if previous and previous['schema'] == S5_SCHEMA:
            raise ReleaseError('older cohorts cannot replace observability release state')
        if approval['schema'] == S3_SCHEMA:
            if previous and previous['schema'] == S3_SCHEMA and journal['phase'] in ('ROLLED_BACK', 'ABORTED'):
                self._matches(previous, False)
                return
            if (previous is None or journal['phase'] != 'COMMITTED'
                    or (previous['schema'], previous.get('cohort'), previous['commit'], previous['artifact_sha256'])
                    != (6, ADAPTIVE_NAME, ADAPTIVE_COMMIT, ADAPTIVE_ARTIFACT)):
                raise ReleaseError('scalability publication requires the committed schema 6 baseline')
            self._matches(previous, True)
            return
        if previous and previous['schema'] == S3_SCHEMA:
            raise ReleaseError('older cohorts cannot replace scalability release state')
        if approval['schema'] == 1:
            if journal and journal['approval']['schema'] in (2, 4, 5, 6):
                raise ReleaseError('PR #2 publication cannot replace a later release state')
            return
        if approval['schema'] == 6:
            previous = None if journal is None else journal['approval']
            if (previous is None or journal['phase'] != 'COMMITTED'
                    or (previous['schema'], previous.get('cohort'), previous['commit'], previous['artifact_sha256'])
                    != (5, V11_NAME, V11_COMMIT, V11_ARTIFACT)):
                raise ReleaseError('adaptive topology requires the committed topology v1.1 release')
            self._matches(previous, True)
            return
        if approval['schema'] == 5:
            previous = None if journal is None else journal['approval']
            if (previous is None or journal['phase'] != 'COMMITTED'
                    or (previous['schema'], previous.get('cohort'), previous['commit'], previous['artifact_sha256'])
                    != (4, SIDEBAR_NAME, SIDEBAR_COMMIT, SIDEBAR_ARTIFACT)):
                raise ReleaseError('topology v1.1 requires the committed sidebar release')
            self._matches(previous, True)
            return
        if approval['schema'] == 4:
            previous = None if journal is None else journal['approval']
            if (previous is None or journal['phase'] != 'COMMITTED'
                    or (previous['schema'], previous.get('cohort'), previous['commit'], previous['artifact_sha256'])
                    != (2, TOPOLOGY_NAME, TOPOLOGY_COMMIT, TOPOLOGY_ARTIFACT)):
                raise ReleaseError('sidebar requires the committed PR #4 release')
            self._matches(previous, True)
            return
        if journal is None:
            raise ReleaseError('topology requires a committed PR #2 release')
        previous = journal['approval']
        if previous['schema'] == 4:
            raise ReleaseError('topology cannot replace sidebar release state')
        if previous['schema'] == 5:
            raise ReleaseError('PR #4 cannot replace topology v1.1 release state')
        if previous['schema'] == 6:
            raise ReleaseError('PR #4 cannot replace adaptive topology release state')
        if previous['schema'] == 1 and (
                journal['phase'], previous['commit'], previous['artifact_sha256']
        ) != ('COMMITTED', PR2_COMMIT, PR2_ARTIFACT):
            raise ReleaseError('topology requires a committed PR #2 release')

    def _maintenance(self, approval):
        value = self.control.json('maintenance.json')
        exact_keys(value, {'approval_id', 'expires_at', 'drained', 'startup_guard_installed'})
        if (value['approval_id'] != approval['approval_id']
                or type(value['expires_at']) is not int or value['expires_at'] <= self.clock()
                or value['drained'] is not True or value['startup_guard_installed'] is not True):
            raise ReleaseError('maintenance freeze or startup guard is not attested')

    def _journal(self):
        saved = self.state.optional('current.json', limit=128 * 1024)
        if saved is None:
            return None
        from .common import decode
        value = decode(saved[0])
        exact_keys(value, {'schema', 'phase', 'approval', 'backups', 'baseline', 'reason'})
        if (type(value['schema']) is not int or value['schema'] != 1
                or not isinstance(value['phase'], str) or value['phase'] not in PHASES):
            raise ReleaseError('unrecognized journal')
        approval_document(value['approval'])
        exact_keys(value['backups'], approval_files(value['approval']))
        if not isinstance(value['baseline'], dict) or not isinstance(value['reason'], str):
            raise ReleaseError('invalid recovery journal')
        for name, metadata in value['backups'].items():
            before = value['approval']['files'][name]['before']
            if metadata is None:
                if before is not None:
                    raise ReleaseError('missing recovery metadata')
            else:
                exact_keys(metadata, {'uid', 'gid', 'mode', 'atime_ns', 'mtime_ns'})
                if before is None or any(type(x) is not int for x in metadata.values()):
                    raise ReleaseError('invalid recovery metadata')
                if (metadata['uid'], metadata['gid'], metadata['mode']) != (
                        self.layout.owner, self.layout.group, file_mode(name)):
                    raise ReleaseError('unapproved recovery metadata')
        return value

    def _save(self, journal, phase, reason=''):
        journal['phase'] = phase
        journal['reason'] = reason
        self.state.write_json('current.json', journal)
        event = str(time.time_ns()) + '-' + secrets.token_hex(8) + '.json'
        self.state.write_json('events/' + journal['approval']['approval_id'] + '/' + event, {
            'approval_id': journal['approval']['approval_id'], 'commit': journal['approval']['commit'],
            'phase': phase, 'reason': reason, 'time': int(self.clock()),
        }, exclusive=True)

    def _backup_name(self, approval, name):
        return 'backups/' + approval['approval_id'] + '/' + name

    def _backup(self, approval):
        metadata = {}
        for name in approval_files(approval):
            current = self._current(name)
            metadata[name] = current[1] if current else None
            if current:
                backup_name = self._backup_name(approval, name)
                existing = self.state.optional(backup_name, limit=file_limit(name))
                if existing is None:
                    self.state.write(backup_name, current[2], exclusive=True)
                elif digest(existing[0]) != current[0]['sha256']:
                    raise ReleaseError('existing backup does not match production')
        try:
            for name in approval_files(approval):
                expected = approval['files'][name]['before']
                if expected is None:
                    if metadata[name] is not None:
                        raise ReleaseError('unexpected restoration metadata')
                    continue
                data, stored = self.state.read(self._backup_name(approval, name), limit=file_limit(name))
                if ({'sha256': digest(data), 'size': len(data)} != expected
                        or stored['uid'] != self.layout.owner or stored['gid'] != self.layout.group
                        or stored['mode'] != 0o600 or metadata[name] is None):
                    raise ReleaseError('pre-interruption backup verification failed')
            self._matches(approval, False)
        except (ReleaseError, OSError):
            event = 'events/' + approval['approval_id'] + '/backup-' + secrets.token_hex(16) + '.json'
            self.state.write_json(event, {'approval_id': approval['approval_id'],
                                         'reason': 'backup_verification_failed'}, exclusive=True)
            raise
        return metadata

    def _operation(self):
        value = self.state.optional('service-operation.json')
        if value is None:
            return None
        from .common import decode
        record = decode(value[0])
        exact_keys(record, {'schema', 'operation_id', 'approval_id', 'action', 'status',
                            'publisher', 'controller'})
        if (type(record['schema']) is not int or record['schema'] != 1
                or record['action'] not in ('start', 'stop')
                or record['status'] not in ('intent', 'running', 'complete', 'reconciled')):
            raise ReleaseError('invalid service operation')
        hex_string(record['operation_id'], 32)
        hex_string(record['approval_id'], 32)
        for key in ('publisher', 'controller'):
            identity = record[key]
            if identity is None and key == 'controller' and record['status'] != 'running':
                continue
            exact_keys(identity, {'pid', 'start_ticks', 'boot_id'})
            integer(identity['pid'], 2, 2**31)
            integer(identity['start_ticks'], 1, 2**63)
            if (not isinstance(identity['boot_id'], str)
                    or re.fullmatch('[0-9a-f-]{36}', identity['boot_id']) is None):
                raise ReleaseError('invalid controller identity')
        return record

    def _operate(self, journal, action):
        previous = self._operation()
        if previous and previous['status'] in ('intent', 'running'):
            raise ServiceUncertain('prior service operation unresolved')
        record = {'schema': 1, 'operation_id': secrets.token_hex(16),
                  'approval_id': journal['approval']['approval_id'], 'action': action,
                  'status': 'intent', 'publisher': process_identity(os.getpid()), 'controller': None}
        self.state.write_json('service-operation.json', record)
        def spawned(identity):
            record.update(status='running', controller=identity)
            self.state.write_json('service-operation.json', record)
        def completed():
            record['status'] = 'complete'
            self.state.write_json('service-operation.json', record)
        self.services.perform(action, spawned, completed)
        if self._operation()['status'] != 'complete':
            raise ServiceUncertain('controller completion not established')

    def _reconcile_operation(self, journal):
        try:
            record = self._operation()
            if record is None or record['status'] not in ('intent', 'running'):
                return
            value = self.control.json('controller-recovery.json')
            exact_keys(value, {'schema', 'approval_id', 'operation_id', 'operation_sha256',
                               'expires_at', 'quiescent', 'dashboard_stopped',
                               'uncertain_processes_terminated'})
            if (type(value['schema']) is not int or value['schema'] != 1
                    or value['approval_id'] != journal['approval']['approval_id']
                    or record['approval_id'] != value['approval_id']
                    or value['operation_id'] != record['operation_id']
                    or value['operation_sha256'] != digest(canonical(record))
                    or type(value['expires_at']) is not int or value['expires_at'] <= self.clock()
                    or any(value[k] is not True for k in
                           ('quiescent', 'dashboard_stopped', 'uncertain_processes_terminated'))
                    or not self.services.recovery_quiescent(record) or not self.services.stopped()):
                raise ReleaseError('controller reconciliation is not attested')
            record['status'] = 'reconciled'
            self.state.write_json('service-operation.json', record)
        except (ReleaseError, OSError) as exc:
            self._save(journal, 'MANUAL_INTERVENTION', 'service_operation_unresolved')
            raise ServiceUncertain('service control uncertain; operator reconciliation required') from exc

    def _verify_recovery(self, journal):
        files = {}
        approval = journal['approval']
        self._prerequisites(approval)
        for name in approval_files(approval):
            current = self._current(name)
            actual = current[0] if current else None
            entry = approval['files'][name]
            target = {k: entry[k] for k in ('sha256', 'size')}
            if actual not in (entry['before'], target):
                raise ReleaseError('unrecognized production changes prevent recovery')
            if entry['before'] is not None:
                data, _ = self.state.read(self._backup_name(approval, name), limit=file_limit(name))
                if {'sha256': digest(data), 'size': len(data)} != entry['before']:
                    raise ReleaseError('recovery backup integrity mismatch')
                files[name] = data
        return files

    def _rollback(self, journal):
        try:
            self._reconcile_operation(journal)
            files = self._verify_recovery(journal)
            self._save(journal, 'ROLLBACK_STOPPING', 'release_failed')
            if not self.services.stopped():
                self._operate(journal, 'stop')
            if not self.services.stopped():
                raise ReleaseError('Dashboard did not stop for recovery')
            self._save(journal, 'ROLLING_BACK', 'release_failed')
            for name in approval_files(journal['approval']):
                self._verify_recovery(journal)
                if name in files:
                    self.app.write(name, files[name], journal['backups'][name])
                elif self._current(name) is not None:
                    self.app.remove_verified(
                        name, journal['approval']['files'][name]['sha256'], limit=file_limit(name))
            self._matches(journal['approval'], False)
            self._save(journal, 'ROLLBACK_READY', 'release_failed')
            self._operate(journal, 'start')
            self.services.validate(journal['approval'], journal['baseline'], rollback=True)
            self._save(journal, 'ROLLED_BACK', 'release_failed')
        except Exception as exc:
            if isinstance(exc, ServiceUncertain) or self._pending_operation():
                self._save(journal, 'MANUAL_INTERVENTION', 'service_operation_unresolved')
                raise ReleaseError('service control uncertain; operator intervention required') from exc
            self._save(journal, 'MANUAL_INTERVENTION', 'recovery_failed')
            raise ReleaseError('automatic recovery failed; operator intervention required') from exc

    def _recover(self, journal):
        self.services.combined = journal['approval']['schema'] in (S3_SCHEMA, S5_SCHEMA)
        self._maintenance(journal['approval'])
        self._reconcile_operation(journal)
        if self._operation() is None and journal['phase'] in (
                'STOPPING', 'INSTALLED', 'ROLLBACK_STOPPING', 'ROLLBACK_READY'):
            self._save(journal, 'MANUAL_INTERVENTION', 'legacy_controller_untracked')
            raise ServiceUncertain('legacy controller state requires operator intervention')
        if journal['phase'] in ('READY', 'STOPPING') and self.services.running():
            self._matches(journal['approval'], False)
            self._save(journal, 'ABORTED', 'interrupted_before_install')
            raise ReleaseError('interrupted attempt consumed; baseline remains installed')
        self._rollback(journal)
        raise ReleaseError('interrupted attempt rolled back; new approval required')

    def publish(self):
        with self.state.lock('publisher.lock'):
            journal = self._journal()
            if journal and (journal['phase'] not in TERMINAL or self._pending_operation()
                            or (journal['phase'] == 'MANUAL_INTERVENTION'
                                and journal['reason'] == 'service_operation_unresolved')):
                return self._recover(journal)
            approval = approval_document(self.control.json('approval.json'), self.clock())
            used = self.state.optional('used/' + approval['approval_id'] + '.json', limit=1024)
            if used:
                if (journal and journal['approval'] == approval and journal['phase'] == 'COMMITTED'):
                    self._matches(approval, True)
                    return 'already-current'
                raise ReleaseError('approval consumed; independent reapproval required')
            if journal and journal['phase'] == 'MANUAL_INTERVENTION':
                raise ReleaseError('operator must resolve the prior failed recovery')
            self._transition(approval, journal)
            self.services.combined = approval['schema'] in (S3_SCHEMA, S5_SCHEMA)
            self._maintenance(approval)
            self._matches(approval, False)
            artifact, _ = self.inbox.read(approval['approval_id'] + '.tar', MAX_ARTIFACT,
                                          private=True, owner=self.layout.upload_owner)
            files = artifact_files(artifact, approval)
            for name, data in files.items():
                staged = 'staged/' + approval['approval_id'] + '/' + name
                existing = self.state.optional(staged, limit=file_limit(name))
                if existing is None:
                    self.state.write(staged, data, exclusive=True)
                elif existing[0] != data:
                    raise ReleaseError('verified staging is inconsistent')
            with self.locks.lock('.publisher-probe.lock'):
                self.services.lock_probe(self.layout.locks / '.publisher-probe.lock')
            baseline = self.services.preflight(approval)
            self._maintenance(approval)
            self._matches(approval, False)
            backups = self._backup(approval)
            if approval_document(self.control.json('approval.json'), self.clock()) != approval:
                raise ReleaseError('approval changed during preparation')
            self._maintenance(approval)
            journal = {'schema': 1, 'phase': 'READY', 'approval': approval, 'backups': backups,
                       'baseline': baseline, 'reason': ''}
            self.state.write_json('used/' + approval['approval_id'] + '.json',
                                  {'commit': approval['commit']}, exclusive=True)
            self._save(journal, 'READY')
            try:
                self._save(journal, 'STOPPING')
                self._operate(journal, 'stop')
                if not self.services.stopped():
                    raise ReleaseError('Dashboard did not stop')
                self._save(journal, 'STOPPED')
                self._matches(approval, False)
                self._save(journal, 'INSTALLING')
                for name in approval_files(approval):
                    staged, _ = self.state.read('staged/' + approval['approval_id'] + '/' + name,
                                                limit=file_limit(name))
                    if digest(staged) != approval['files'][name]['sha256']:
                        raise ReleaseError('staged content changed')
                    metadata = {'uid': self.layout.owner, 'gid': self.layout.group, 'mode': file_mode(name)}
                    self.app.write(name, staged, metadata)
                self._matches(approval, True)
                self._save(journal, 'INSTALLED')
                self._operate(journal, 'start')
                self._save(journal, 'VERIFYING')
                self.services.validate(approval, baseline)
                self._save(journal, 'COMMITTED')
                return 'committed'
            except Exception as exc:
                if isinstance(exc, ServiceUncertain) or self._pending_operation():
                    self._save(journal, 'MANUAL_INTERVENTION', 'service_operation_unresolved')
                    raise ReleaseError('service control uncertain; operator review required') from exc
                if journal['phase'] == 'STOPPING' and not self.services.stopped():
                    self._save(journal, 'MANUAL_INTERVENTION', 'stop_failed')
                    raise ReleaseError('stop failed; code unchanged; operator review required') from exc
                self._rollback(journal)
                raise ReleaseError('release failed and was rolled back') from exc

    def _pending_operation(self):
        try:
            record = self._operation()
            return record is not None and record['status'] in ('intent', 'running')
        except (ReleaseError, OSError):
            return True

    def startup_allowed(self):
        try:
            journal = self._journal()
            operation = self._operation()
            if operation and operation['status'] in ('intent', 'running'):
                if (operation['action'] != 'start' or journal is None
                        or operation['approval_id'] != journal['approval']['approval_id']
                        or not controller_ancestor(operation['controller'])):
                    return False
            if journal is None:
                approval = approval_document(self.control.json('approval.json'))
                self._matches(approval, False)
            elif journal['phase'] in START_TARGET:
                self._matches(journal['approval'], True)
            elif journal['phase'] in START_BEFORE:
                self._matches(journal['approval'], False)
            else:
                return False
            return True
        except (ReleaseError, OSError):
            return False


def main(argv=None, guard=False):
    if (sys.argv[1:] if argv is None else argv):
        print('arguments are not accepted', file=sys.stderr)
        return 64
    if os.geteuid() != 0:
        print('an independently authorized root entry point is required', file=sys.stderr)
        return 77
    publisher = None
    try:
        layout = Layout.production()
        for path in (layout.app, layout.control, layout.state, layout.locks):
            verify_absolute_ancestors(path)
        verify_absolute_ancestors(layout.inbox, upload_leaf=True)
        from .runtime import OpenRCServices
        publisher = Publisher(layout, OpenRCServices(layout))
        if guard:
            return 0 if publisher.startup_allowed() else 1
        print(publisher.publish())
        return 0
    except Exception:
        print('release refused or failed; authorized operator must inspect protected state', file=sys.stderr)
        return 1
    finally:
        if publisher:
            publisher.close()
