from __future__ import annotations

import atexit
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
import fcntl
import gzip
import io
import json
import logging
import os
from queue import Empty, Full, Queue
import re
import shutil
import stat
import sys
from threading import Event, Thread
import time
from uuid import uuid4


MIB = 1024 * 1024
SEGMENTS = {'dashboard': 7 * MIB, 'collector': 4 * MIB}
RETAINED = 7
MAX_RECORD = 8192
LOG_DIR = '/var/log/nagios-observability'
REQUEST_ID = ContextVar('observability_request_id', default=None)
_SYMBOL = re.compile(r'[A-Za-z0-9_<>.]{1,96}\Z')
_METHODS = frozenset(('GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'))
_SAMPLE = frozenset(('/dashboard/stats', '/monitoring/<page>/data', '/monitoring/<page>/alarm-state'))
_runtime = None


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def open_directory(path):
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    info = os.fstat(fd)
    if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.geteuid(), os.getegid(), 0o700):
        os.close(fd)
        raise PermissionError('observability directory metadata')
    return fd


def open_private(directory, name, flags):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600, dir_fd=directory)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
                os.geteuid(), os.getegid(), 0o600)):
        os.close(fd)
        raise PermissionError('observability file metadata')
    return fd


class LogFiles:
    def __init__(self, directory, service, limit):
        self.directory = directory
        self.name = service + '.jsonl'
        self.limit = limit
        self.dirfd = self.lockfd = self.stream = None
        self.size = 0

    def _connect(self):
        if self.dirfd is not None:
            return
        self.dirfd = open_directory(self.directory)
        try:
            self.lockfd = open_private(self.dirfd, self.name + '.lock', os.O_WRONLY | os.O_CREAT)
            fcntl.flock(self.lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.close()
            raise

    def _rotation(self, index):
        return f'{self.name}.{index}.gz'

    def _unlink(self, name):
        try:
            os.unlink(name, dir_fd=self.dirfd)
        except FileNotFoundError:
            pass

    def _replace(self, source, target):
        os.replace(source, target, src_dir_fd=self.dirfd, dst_dir_fd=self.dirfd)

    def _rollover(self):
        self.stream.close()
        self.stream = None
        scratch = self.name + '.gzip-tmp'
        self._unlink(scratch)
        self._unlink(self._rotation(RETAINED))
        try:
            with os.fdopen(open_private(self.dirfd, self.name, os.O_RDONLY), 'rb') as source:
                with os.fdopen(open_private(self.dirfd, scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL), 'wb') as target:
                    with gzip.GzipFile(filename='', fileobj=target, mode='wb', compresslevel=3, mtime=0) as archive:
                        shutil.copyfileobj(source, archive, length=64 * 1024)
            for index in range(RETAINED - 1, 0, -1):
                try:
                    self._replace(self._rotation(index), self._rotation(index + 1))
                except FileNotFoundError:
                    continue
            self._replace(scratch, self._rotation(1))
            self._unlink(self.name)
        finally:
            self._unlink(scratch)

    def _open_active(self):
        self._connect()
        self._unlink(self.name + '.gzip-tmp')
        fd = open_private(self.dirfd, self.name, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        self.size = os.fstat(fd).st_size
        self.stream = os.fdopen(fd, 'wb', buffering=0)

    def write(self, payload):
        if self.stream is None:
            self._open_active()
        if self.size + len(payload) > self.limit and self.size:
            self._rollover()
            self._open_active()
        count = self.stream.write(payload)
        if count != len(payload):
            os.ftruncate(self.stream.fileno(), self.size)
            raise OSError('short log write')
        self.size += count

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None
        for attr in ('lockfd', 'dirfd'):
            fd = getattr(self, attr)
            if fd is not None:
                os.close(fd)
                setattr(self, attr, None)


class EventLog:
    def __init__(self, directory, service, *, limit=None, queue_size=512, retry_seconds=5):
        self.service = service
        self.queue = Queue(maxsize=queue_size)
        self.stop = Event()
        self.files = LogFiles(directory, service, SEGMENTS[service] if limit is None else limit)
        self.retry_seconds = retry_seconds
        self.queue_drops = self.write_failures = 0
        self.worker = Thread(target=self._run, daemon=True, name='observability-writer')
        self.worker.start()

    def emit(self, event, **fields):
        if self.stop.is_set():
            return
        try:
            self.queue.put_nowait({'timestamp': timestamp(), 'service': self.service, 'event': event, **fields})
        except Full:
            self.queue_drops += 1

    def _run(self):
        retry_at = 0
        try:
            while not self.stop.is_set() or not self.queue.empty():
                try:
                    event = self.queue.get(timeout=.1)
                except Empty:
                    continue
                try:
                    if time.monotonic() < retry_at:
                        self.write_failures += 1
                        continue
                    data = (json.dumps(event, ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
                    if len(data) > min(MAX_RECORD, self.files.limit):
                        self.queue_drops += 1
                    else:
                        self.files.write(data)
                except (OSError, TypeError, ValueError):
                    self.write_failures += 1
                    retry_at = time.monotonic() + self.retry_seconds
                finally:
                    self.queue.task_done()
        finally:
            self.files.close()

    def status(self):
        return {'writer_running': self.worker.is_alive(), 'queue_drops': self.queue_drops,
                'write_failures': self.write_failures}

    def close(self):
        self.stop.set()
        self.worker.join(timeout=1)


def _symbol(value):
    return value if isinstance(value, str) and _SYMBOL.fullmatch(value) else 'unknown'


def exception_details(exception_type, traceback):
    frames = deque(maxlen=20)
    while traceback is not None:
        frame = traceback.tb_frame
        frames.append({
            'module': _symbol(frame.f_globals.get('__name__')),
            'function': _symbol(frame.f_code.co_name),
            'line': traceback.tb_lineno,
        })
        traceback = traceback.tb_next
    return {'exception': _symbol(exception_type.__name__), 'frames': list(frames)}


class SafeHandler(logging.Handler):
    def __init__(self, sink):
        super().__init__(logging.WARNING)
        self.sink = sink

    def emit(self, record):
        fields = {'level': logging.getLevelName(record.levelno), 'logger': _symbol(record.name),
                  'function': _symbol(record.funcName), 'line': record.lineno,
                  'request_id': REQUEST_ID.get()}
        if record.exc_info and record.exc_info[0] is not None:
            fields.update(exception_details(record.exc_info[0], record.exc_info[2]))
        self.sink.emit('python_log', **fields)


class _DiscardStream(io.TextIOBase):
    def write(self, text):
        return len(text)


def start(service):
    global _runtime
    if os.environ.get('NAGIOS_OBSERVABILITY_DISABLED') == '1':
        return
    try:
        sink = EventLog(os.environ.get('NAGIOS_OBSERVABILITY_LOG_DIR', LOG_DIR), service)
    except (OSError, RuntimeError):
        return
    _runtime = sink
    root = logging.getLogger()
    root.handlers[:] = [SafeHandler(sink)]
    root.setLevel(logging.WARNING)

    def capture(kind, _value, trace):
        sink.emit('uncaught_exception', **exception_details(kind, trace))
        sink.close()

    sys.stdout = sys.stderr = _DiscardStream()
    sys.excepthook = capture
    atexit.register(sink.close)
    sink.emit('process_start')


def runtime():
    return _runtime


def install_request_logging(app):
    from flask import g, request

    sink = runtime()
    if sink is None:
        return

    @app.before_request
    def start_timing():
        g.observability_id = uuid4().hex
        g.observability_token = REQUEST_ID.set(g.observability_id)
        g.observability_start = time.perf_counter_ns()

    @app.after_request
    def finish_timing(response):
        if not hasattr(g, 'observability_start'):
            return response
        correlation = g.observability_id
        response.headers['X-Request-ID'] = correlation
        route = request.url_rule.rule if request.url_rule is not None else '<unmatched>'
        status = response.status_code
        if status < 400 and (route in _SAMPLE or route == '/health'):
            if route == '/health' or int(correlation[-2:], 16) >= 26:
                return response
        sink.emit('request', method=request.method if request.method in _METHODS else 'OTHER',
                  route=route, status=status, request_id=correlation,
                  duration_ms=round((time.perf_counter_ns() - g.observability_start) / 1e6, 3))
        return response

    @app.teardown_request
    def finish_context(_error):
        token = g.pop('observability_token', None)
        if token is not None:
            REQUEST_ID.reset(token)
