"""Encrypted store for templates, the extraction ledger, feedback and learned rules.

Production keeps it in S3 at SIGCARE_TEMPLATE_S3_URI (s3://<bucket>/<prefix>/);
local files (SIGCARE_TEMPLATE_DIR) are for development. Both use the same layout,
the same encryption and the same optimistic concurrency, so a store can be copied
between them:

    templates.json.enc        templates, layout locks, relearning queue, learning runs (small)
    ledger/<hash>.enc         per extraction: the record sent downstream (expires) + location index
    feedback/<yyyy>/<MMM>/<dd>/<extraction id>-<id>.json.enc
                              one per approved record, in the folder of the day it was received:
                              prescription number, file name, extraction date, the OCR output
                              sent, the user-approved output and the differences (retention period)
    feedback-index/<hash>.enc per approved record: outcome and where its file is (no patient data)
    learning/<hash>.enc       learned rules (current + monthly history) and monthly reports
    datakey.kms               only with KMS: the data key, wrapped by KMS

With SIGCARE_FEEDBACK_S3_URI set (S3 only), the dated feedback files live there instead,
e.g. s3://<bucket>/feedback/<yyyy>/<MMM>/<dd>/... beside s3://<bucket>/templates/.

Every object is AES-256-GCM encrypted by the application before it is written
(crypto.py); in S3 it is additionally encrypted with SSE-KMS. Names are hashes, so no
extraction, feedback, template or patient identifier appears in an object name; dated
feedback files are named by extraction id (a job hash and prescription number).

Concurrency: the api and worker containers share the store. Every write of the main
object is conditional on the version that was read (S3 If-Match / If-None-Match; a
file lock locally); on a conflict the change is re-applied to the latest version.

MemoryStore has the same interface without any storage; tests use it.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import random
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:                                   # POSIX (the Docker image); Windows dev runs single-process
    import fcntl
except ImportError:                    # pragma: no cover
    fcntl = None

LOG = logging.getLogger(__name__)
RECORD_DIRS = {'EXTRACTION#': 'ledger', 'LOCATION#': 'ledger', 'FEEDBACK#': 'feedback-index',
               'MODEL#': 'learning', 'REPORT#': 'learning',
               # Labels found beside approved values on a re-read page (no values): reused by retraining.
               'EVIDENCE#': 'evidence'}
DOCUMENT_ROOT = 'feedback/'              # dated feedback files: feedback/<yyyy>/<MMM>/<dd>/<name>.json.enc
MONTHS = ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec')


def _check_document_name(name: str) -> None:
    if not name.startswith(DOCUMENT_ROOT) or '..' in name or name.startswith('/') or not name.endswith('.enc'):
        raise ValueError(f'not a feedback document name: {name!r}')


def document_date(name: str):
    """The day folder of a feedback document (feedback/<yyyy>/<MMM>/<dd>/...), or None."""
    from datetime import date
    parts = name.split('/')
    try:
        return date(int(parts[1]), MONTHS.index(parts[2][:3].lower()) + 1, int(parts[3]))
    except (IndexError, ValueError):
        return None
MAIN = 'templates.json.enc'
MAX_RETRIES = 25


def _backoff(attempt: int) -> None:
    """Short random pause before retrying a conflicting write, growing with each attempt,
    so the api and worker never keep colliding in lockstep (at most ~0.5 s per wait)."""
    time.sleep(random.uniform(0, min(0.5, 0.005 * 2 ** attempt)))


class ConditionFailed(Exception):
    """A conditional write did not apply. index = position of the failing op in a transaction."""

    def __init__(self, index: int | None = None):
        super().__init__(f'condition failed (op {index})')
        self.index = index


class PreconditionFailed(Exception):
    """The stored object changed since it was read (or exists when it should not)."""


@dataclass
class Put:
    item: dict[str, Any]
    if_absent: bool = False


@dataclass
class Update:
    pk: str
    sk: str
    expect: dict[str, Any] = field(default_factory=dict)   # attribute == value, all must hold
    set: dict[str, Any] = field(default_factory=dict)
    add: dict[str, int] = field(default_factory=dict)      # numeric increments
    remove: tuple[str, ...] = ()
    must_exist: bool = True
    append: dict[str, Any] = field(default_factory=dict)    # list attribute += [value] (skipped if present)


def _copy(value):
    return json.loads(json.dumps(value, default=str))


def _check_put(current: dict | None, op: Put, index=None) -> None:
    if op.if_absent and current is not None:
        raise ConditionFailed(index)


def _check_update(current: dict | None, op: Update, index=None) -> None:
    if current is None:
        if op.must_exist or op.expect:
            raise ConditionFailed(index)
        return
    for name, value in op.expect.items():
        if current.get(name) != value:
            raise ConditionFailed(index)


def _apply_update(current: dict | None, op: Update) -> dict:
    item = dict(current or {'pk': op.pk, 'sk': op.sk})
    item.update(_copy(op.set))
    for name, inc in op.add.items():
        item[name] = int(item.get(name) or 0) + int(inc)
    for name, value in op.append.items():
        values = list(item.get(name) or [])
        value = _copy(value)
        if value not in values:
            values.append(value)
        item[name] = values
    for name in op.remove:
        item.pop(name, None)
    return item


def _documents_past_retention(names, now: float, feedback_retention_days: int) -> list[str]:
    """Feedback documents whose day folder is older than the retention period."""
    if feedback_retention_days <= 0:
        return []
    from datetime import date, timedelta
    cutoff = date.fromtimestamp(now) - timedelta(days=feedback_retention_days)
    return [n for n in names if (d := document_date(n)) is not None and d < cutoff]


def _expired(item: dict, now: float, feedback_retention_days: int) -> bool:
    if item['pk'].startswith(('EXTRACTION#', 'LOCATION#')):
        return bool(item.get('ttl')) and int(item['ttl']) < now
    if item['pk'].startswith(('FEEDBACK#', 'EVIDENCE#')) and feedback_retention_days > 0 and item.get('received_at'):
        from datetime import datetime
        received = datetime.fromisoformat(str(item['received_at']).replace('Z', '+00:00')).timestamp()
        return received < now - feedback_retention_days * 86400
    return False


class Store:
    def get(self, pk: str, sk: str) -> dict[str, Any] | None: ...
    def put(self, item: dict[str, Any], if_absent: bool = False) -> None: ...
    def update(self, op: Update) -> dict[str, Any]: ...
    def transact(self, ops: list[Put | Update]) -> None: ...
    def query_gsi1(self, gsi1pk: str, limit: int | None = None) -> list[dict[str, Any]]: ...
    def query_pk(self, pk: str) -> list[dict[str, Any]]: ...
    def scan(self, prefix: str) -> list[dict[str, Any]]: ...
    def delete_record(self, pk: str, sk: str) -> None: ...
    # Dated feedback documents (one encrypted JSON file each, under feedback/)
    def put_document(self, name: str, value: dict, if_absent: bool = False) -> None: ...
    def get_document(self, name: str) -> dict | None: ...
    def list_documents(self, prefix: str = DOCUMENT_ROOT) -> list[str]: ...
    def delete_document(self, name: str) -> None: ...
    def purge(self, now: float, feedback_retention_days: int) -> dict[str, int]:
        return {'ledger': 0, 'feedback': 0}


# ---------------------------------------------------------------------------
# In-memory store (tests)
# ---------------------------------------------------------------------------
class MemoryStore(Store):
    def __init__(self):
        self._lock = threading.RLock()
        self._items: dict[str, dict[str, Any]] = {}
        self._documents: dict[str, dict] = {}

    @staticmethod
    def _key(pk, sk):
        return f'{pk}|{sk}'

    def get(self, pk, sk):
        with self._lock:
            item = self._items.get(self._key(pk, sk))
            return _copy(item) if item is not None else None

    def put(self, item, if_absent=False):
        with self._lock:
            _check_put(self._items.get(self._key(item['pk'], item['sk'])), Put(item, if_absent))
            self._items[self._key(item['pk'], item['sk'])] = _copy(item)

    def update(self, op):
        with self._lock:
            current = self._items.get(self._key(op.pk, op.sk))
            _check_update(current, op)
            self._items[self._key(op.pk, op.sk)] = _apply_update(current, op)
            return _copy(self._items[self._key(op.pk, op.sk)])

    def transact(self, ops):
        with self._lock:
            for i, op in enumerate(ops):
                if isinstance(op, Put):
                    _check_put(self._items.get(self._key(op.item['pk'], op.item['sk'])), op, i)
                else:
                    _check_update(self._items.get(self._key(op.pk, op.sk)), op, i)
            for op in ops:
                if isinstance(op, Put):
                    self._items[self._key(op.item['pk'], op.item['sk'])] = _copy(op.item)
                else:
                    self._items[self._key(op.pk, op.sk)] = _apply_update(self._items.get(self._key(op.pk, op.sk)), op)

    def query_gsi1(self, gsi1pk, limit=None):
        with self._lock:
            items = sorted((i for i in self._items.values() if i.get('gsi1pk') == gsi1pk),
                           key=lambda i: str(i.get('gsi1sk', '')))
            return _copy(items[:limit] if limit else items)

    def query_pk(self, pk):
        with self._lock:
            return _copy(sorted((i for i in self._items.values() if i.get('pk') == pk), key=lambda i: i['sk']))

    def scan(self, prefix):
        with self._lock:
            return _copy([i for i in self._items.values() if i['pk'].startswith(prefix)])

    def delete_record(self, pk, sk):
        with self._lock:
            self._items.pop(self._key(pk, sk), None)

    def put_document(self, name, value, if_absent=False):
        _check_document_name(name)
        with self._lock:
            if if_absent and name in self._documents:
                raise ConditionFailed()
            self._documents[name] = _copy(value)

    def get_document(self, name):
        with self._lock:
            doc = self._documents.get(name)
            return _copy(doc) if doc is not None else None

    def list_documents(self, prefix=DOCUMENT_ROOT):
        with self._lock:
            return sorted(n for n in self._documents if n.startswith(prefix))

    def delete_document(self, name):
        with self._lock:
            self._documents.pop(name, None)

    def purge(self, now, feedback_retention_days):
        with self._lock:
            removed = {'ledger': 0, 'feedback': 0}
            gone: set[str] = set()
            for key, item in list(self._items.items()):
                if _expired(item, now, feedback_retention_days):
                    del self._items[key]
                    if item['pk'].startswith('FEEDBACK#'):
                        if item.get('document'):
                            gone.add(item['document'])
                    elif item['pk'].startswith('EXTRACTION#'):
                        removed['ledger'] += 1
            gone |= set(_documents_past_retention(self._documents, now, feedback_retention_days))
            for name in gone:
                if self._documents.pop(name, None) is not None:
                    removed['feedback'] += 1
            return removed


# ---------------------------------------------------------------------------
# Object back ends: S3 (production) and local files (development)
# ---------------------------------------------------------------------------
class LocalBackend:
    """Files under a directory; conditional writes are checked under an exclusive file lock."""

    def __init__(self, directory: str | Path):
        self.root = Path(directory)
        self._thread_lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        self._lock_path = self.root / '.lock'
        self._lock_path.touch(exist_ok=True)
        os.chmod(self._lock_path, 0o600)

    def describe(self) -> str:
        return str(self.root)

    @contextlib.contextmanager
    def _locked(self):
        with self._thread_lock:
            if fcntl is None:
                yield
                return
            with open(self._lock_path, 'r+b') as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh, fcntl.LOCK_UN)

    @staticmethod
    def _etag(path: Path) -> str | None:
        try:
            st = path.stat()
        except FileNotFoundError:
            return None
        return f'{st.st_mtime_ns}-{st.st_size}-{st.st_ino}'

    def read(self, name: str, if_changed_from: str | None = None):
        path = self.root / name
        for _ in range(3):
            etag = self._etag(path)
            if etag is None:
                return None
            if if_changed_from is not None and etag == if_changed_from:
                return 'unchanged'
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                return None
            if self._etag(path) == etag:
                return data, etag
        return path.read_bytes(), self._etag(path)

    def write(self, name: str, data: bytes, if_match: str | None = None, if_absent: bool = False) -> str:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        with self._locked():
            current = self._etag(path)
            if if_absent and current is not None:
                raise PreconditionFailed(name)
            if if_match is not None and current != if_match:
                raise PreconditionFailed(name)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.tmp-', suffix='.enc')
            try:
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(tmp)
                raise
            return self._etag(path)

    def delete(self, name: str) -> None:
        with self._locked():
            (self.root / name).unlink(missing_ok=True)

    def list(self, subdir: str) -> list[str]:
        folder = self.root / subdir
        return sorted(f'{subdir}/{p.name}' for p in folder.glob('*.enc')) if folder.is_dir() else []

    def list_tree(self, prefix: str) -> list[str]:
        """Every object whose name starts with prefix, in all sub-folders."""
        folder = self.root / prefix.rstrip('/').rsplit('/', 1)[0] if '/' in prefix.rstrip('/') else self.root
        if not folder.is_dir():
            return []
        names = (p.relative_to(self.root).as_posix() for p in folder.rglob('*.enc'))
        return sorted(n for n in names if n.startswith(prefix) and not n.rsplit('/', 1)[-1].startswith('.tmp-'))


def _split_s3_uri(uri: str, setting: str) -> tuple[str, str]:
    bucket, _, prefix = uri[5:].partition('/') if uri.startswith('s3://') else ('', '', '')
    if not bucket:
        raise ValueError(f'{setting} must look like s3://bucket/prefix/, got {uri!r}')
    return bucket, (prefix.strip('/') + '/') if prefix.strip('/') else ''


class S3Backend:
    """Objects under s3://bucket/prefix/ with S3 conditional writes and SSE-KMS.

    feedback_uri (SIGCARE_FEEDBACK_S3_URI), when given, is where the dated feedback files
    go instead of <prefix>/feedback/: feedback/<yyyy>/<MMM>/<dd>/x.json.enc is stored as
    <feedback prefix>/<yyyy>/<MMM>/<dd>/x.json.enc, e.g. a top-level feedback/ folder
    beside templates/. Everything else stays under the template prefix.
    """

    def __init__(self, uri: str, client=None, kms_key_id: str = '', region: str | None = None,
                 feedback_uri: str = ''):
        self.bucket, self.prefix = _split_s3_uri(uri, 'SIGCARE_TEMPLATE_S3_URI')
        self.feedback: tuple[str, str] | None = None
        if feedback_uri:
            fb_bucket, fb_prefix = _split_s3_uri(feedback_uri, 'SIGCARE_FEEDBACK_S3_URI')
            if not fb_prefix:
                # At the bucket root the day folders would sit among the worker's own
                # <yyyy>/<MMM>/<dd>/input/ folders.
                raise ValueError('SIGCARE_FEEDBACK_S3_URI needs a folder, e.g. s3://<bucket>/feedback/')
            if fb_bucket == self.bucket and (fb_prefix.startswith(self.prefix) and self.prefix
                                             or self.prefix.startswith(fb_prefix)):
                raise ValueError('SIGCARE_FEEDBACK_S3_URI must not overlap SIGCARE_TEMPLATE_S3_URI')
            self.feedback = (fb_bucket, fb_prefix)
        self.kms_key_id = kms_key_id
        if client is None:
            import boto3
            from botocore.config import Config as BotoConfig
            client = boto3.client('s3', region_name=region, config=BotoConfig(
                retries={'mode': 'adaptive', 'max_attempts': 8}, connect_timeout=5, read_timeout=30))
        self.s3 = client

    def describe(self) -> str:
        where = f's3://{self.bucket}/{self.prefix}'
        if self.feedback:
            where += f' (feedback: s3://{self.feedback[0]}/{self.feedback[1]})'
        return where

    def _locate(self, name: str) -> tuple[str, str]:
        """(bucket, key) of a store object name."""
        if self.feedback and name.startswith(DOCUMENT_ROOT):
            return self.feedback[0], self.feedback[1] + name[len(DOCUMENT_ROOT):]
        return self.bucket, self.prefix + name

    @staticmethod
    def _code(exc) -> str:
        return str(exc.response.get('Error', {}).get('Code', ''))

    def read(self, name: str, if_changed_from: str | None = None):
        from botocore.exceptions import ClientError
        bucket, key = self._locate(name)
        kwargs = {'Bucket': bucket, 'Key': key}
        if if_changed_from:
            kwargs['IfNoneMatch'] = if_changed_from
        try:
            res = self.s3.get_object(**kwargs)
        except ClientError as exc:
            code = self._code(exc)
            status = exc.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
            if code in ('NoSuchKey', '404', 'NotFound'):
                return None
            if code in ('304', 'NotModified') or status == 304:
                return 'unchanged'
            raise
        return res['Body'].read(), res['ETag']

    def write(self, name: str, data: bytes, if_match: str | None = None, if_absent: bool = False) -> str:
        from botocore.exceptions import ClientError
        bucket, key = self._locate(name)
        kwargs: dict[str, Any] = {'Bucket': bucket, 'Key': key, 'Body': data,
                                  'ContentType': 'application/octet-stream', 'ServerSideEncryption': 'aws:kms'}
        if self.kms_key_id:
            kwargs['SSEKMSKeyId'] = self.kms_key_id
        if if_absent:
            kwargs['IfNoneMatch'] = '*'
        elif if_match:
            kwargs['IfMatch'] = if_match
        try:
            return self.s3.put_object(**kwargs)['ETag']
        except ClientError as exc:
            if self._code(exc) in ('PreconditionFailed', 'ConditionalRequestConflict', '412', '409'):
                raise PreconditionFailed(name) from exc
            raise

    def delete(self, name: str) -> None:
        bucket, key = self._locate(name)
        self.s3.delete_object(Bucket=bucket, Key=key)

    def list(self, subdir: str) -> list[str]:
        return self.list_tree(f'{subdir}/')

    def list_tree(self, prefix: str) -> list[str]:
        """Every object whose name starts with prefix (S3 listing is recursive)."""
        if self.feedback and prefix.startswith(DOCUMENT_ROOT):
            bucket, root, back = self.feedback[0], self.feedback[1], DOCUMENT_ROOT
            prefix = prefix[len(DOCUMENT_ROOT):]
        else:
            bucket, root, back = self.bucket, self.prefix, ''
        names = []
        for page in self.s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=f'{root}{prefix}'):
            names += [back + o['Key'][len(root):] for o in page.get('Contents', []) if o['Key'].endswith('.enc')]
        return sorted(names)


# ---------------------------------------------------------------------------
# Encrypted store over a back end
# ---------------------------------------------------------------------------
class EncryptedStore(Store):
    def __init__(self, backend, cipher):
        self.backend = backend
        self.cipher = cipher
        self._lock = threading.RLock()
        self._cache: tuple[dict, str] | None = None        # (items, etag) of the main object

    # -- objects ------------------------------------------------------------------
    def _decode(self, name: str, data: bytes):
        return json.loads(self.cipher.decrypt(data, name))

    def _encode(self, name: str, value) -> bytes:
        return self.cipher.encrypt(json.dumps(value, ensure_ascii=False, default=str,
                                              separators=(',', ':')).encode(), name)

    @staticmethod
    def _record_name(pk: str, sk: str) -> str | None:
        for prefix, sub in RECORD_DIRS.items():
            if pk.startswith(prefix):
                return f"{sub}/{hashlib.sha256(f'{pk}|{sk}'.encode()).hexdigest()[:40]}.enc"
        return None

    def _main(self) -> tuple[dict, str | None]:
        with self._lock:
            etag = self._cache[1] if self._cache else None
            got = self.backend.read(MAIN, if_changed_from=etag)
            if got == 'unchanged':
                return _copy(self._cache[0]), etag
            if got is None:
                self._cache = None
                return {}, None
            data, etag = got
            items = self._decode(MAIN, data)
            self._cache = (items, etag)
            return _copy(items), etag

    def _mutate_main(self, fn) -> Any:
        """Apply fn(items) to the latest main object and write it back conditionally."""
        for attempt in range(MAX_RETRIES):
            items, etag = self._main()
            result = fn(items)
            try:
                new_etag = self.backend.write(MAIN, self._encode(MAIN, items),
                                              if_match=etag, if_absent=etag is None)
            except PreconditionFailed:
                _backoff(attempt)             # another container wrote first: redo on the latest version
                continue
            with self._lock:
                self._cache = (_copy(items), new_etag)
            return result
        raise RuntimeError('template store is too busy; giving up after repeated write conflicts')

    def _read_record(self, name: str):
        got = self.backend.read(name)
        if got is None:
            return None, None
        data, etag = got
        return self._decode(name, data), etag

    def verify(self) -> None:
        """Read the main object once: fails now (at start-up) if the key cannot decrypt the store."""
        self._main()

    # -- Store interface -------------------------------------------------------------
    def get(self, pk, sk):
        name = self._record_name(pk, sk)
        if name:
            return self._read_record(name)[0]
        items, _ = self._main()
        return items.get(f'{pk}|{sk}')

    def put(self, item, if_absent=False):
        name = self._record_name(item['pk'], item['sk'])
        if name:
            try:
                self.backend.write(name, self._encode(name, item), if_absent=if_absent)
            except PreconditionFailed:
                raise ConditionFailed() from None
            return

        def apply(items):
            key = f"{item['pk']}|{item['sk']}"
            _check_put(items.get(key), Put(item, if_absent))
            items[key] = _copy(item)
        self._mutate_main(apply)

    def update(self, op):
        name = self._record_name(op.pk, op.sk)
        if name:
            for attempt in range(MAX_RETRIES):
                current, etag = self._read_record(name)
                _check_update(current, op)
                new = _apply_update(current, op)
                try:
                    self.backend.write(name, self._encode(name, new), if_match=etag, if_absent=etag is None)
                    return _copy(new)
                except PreconditionFailed:
                    _backoff(attempt)
                    continue
            raise RuntimeError('record kept changing; giving up')

        def apply(items):
            key = f'{op.pk}|{op.sk}'
            _check_update(items.get(key), op)
            items[key] = _apply_update(items.get(key), op)
            return _copy(items[key])
        return self._mutate_main(apply)

    def transact(self, ops):
        """Claim new records first (create-if-absent), then apply all main-object changes in one
        conditional write; if anything fails the claimed records are removed again."""
        claimed: list[str] = []
        try:
            for i, op in enumerate(ops):
                if isinstance(op, Put) and op.if_absent:
                    name = self._record_name(op.item['pk'], op.item['sk'])
                    if name:
                        try:
                            self.backend.write(name, self._encode(name, op.item), if_absent=True)
                        except PreconditionFailed:
                            raise ConditionFailed(i) from None
                        claimed.append(name)
            main_ops = [(i, op) for i, op in enumerate(ops)
                        if not self._record_name(*((op.item['pk'], op.item['sk']) if isinstance(op, Put)
                                                   else (op.pk, op.sk)))]
            if main_ops:
                def apply(items):
                    for i, op in main_ops:
                        if isinstance(op, Put):
                            key = f"{op.item['pk']}|{op.item['sk']}"
                            _check_put(items.get(key), op, i)
                            items[key] = _copy(op.item)
                        else:
                            key = f'{op.pk}|{op.sk}'
                            _check_update(items.get(key), op, i)
                            items[key] = _apply_update(items.get(key), op)
                self._mutate_main(apply)
        except BaseException:
            for name in claimed:
                with contextlib.suppress(Exception):
                    self.backend.delete(name)
            raise
        for op in ops:                       # remaining record writes (not used for claims)
            if isinstance(op, Put) and not op.if_absent and self._record_name(op.item['pk'], op.item['sk']):
                self.put(op.item)
            elif isinstance(op, Update) and self._record_name(op.pk, op.sk):
                self.update(op)

    def _records(self, sub: str):
        for name in self.backend.list(sub):
            record, _ = self._read_record(name)
            if record is not None:
                yield name, record

    def query_gsi1(self, gsi1pk, limit=None):
        if gsi1pk.startswith('FEEDBACK#'):
            items = [r for _, r in self._records('feedback-index') if r.get('gsi1pk') == gsi1pk]
        else:
            items = [i for i in self._main()[0].values() if i.get('gsi1pk') == gsi1pk]
        items.sort(key=lambda i: str(i.get('gsi1sk', '')))
        return _copy(items[:limit] if limit else items)

    def query_pk(self, pk):
        return sorted((i for i in self._main()[0].values() if i.get('pk') == pk), key=lambda i: i['sk'])

    def scan(self, prefix):
        for record_prefix, sub in RECORD_DIRS.items():
            if prefix.startswith(record_prefix) or record_prefix.startswith(prefix):
                return [r for _, r in self._records(sub) if r['pk'].startswith(prefix)]
        return [i for i in self._main()[0].values() if i['pk'].startswith(prefix)]

    def delete_record(self, pk, sk):
        name = self._record_name(pk, sk)
        if name:
            self.backend.delete(name)
            return
        self._mutate_main(lambda items: items.pop(f'{pk}|{sk}', None) and None)

    # -- dated feedback documents -------------------------------------------------
    def put_document(self, name, value, if_absent=False):
        _check_document_name(name)
        try:
            self.backend.write(name, self._encode(name, value), if_absent=if_absent)
        except PreconditionFailed:
            raise ConditionFailed() from None

    def get_document(self, name):
        _check_document_name(name)
        return self._read_record(name)[0]

    def list_documents(self, prefix=DOCUMENT_ROOT):
        if not prefix.startswith(DOCUMENT_ROOT):
            raise ValueError(f'not a feedback document prefix: {prefix!r}')
        return self.backend.list_tree(prefix)

    def delete_document(self, name):
        _check_document_name(name)
        self.backend.delete(name)

    def purge(self, now, feedback_retention_days):
        """Expired ledger records; feedback (index and dated file) past its retention period."""
        removed = {'ledger': 0, 'feedback': 0}
        gone: set[str] = set()
        for sub in ('ledger', 'feedback-index', 'evidence'):
            for name, record in list(self._records(sub)):
                if _expired(record, now, feedback_retention_days):
                    self.backend.delete(name)
                    if record['pk'].startswith('FEEDBACK#'):
                        if record.get('document'):
                            gone.add(record['document'])
                    elif record['pk'].startswith('EXTRACTION#'):
                        removed['ledger'] += 1
        gone |= set(_documents_past_retention(self.list_documents(), now, feedback_retention_days))
        for name in sorted(gone):
            if self._read_record(name)[0] is not None:
                self.backend.delete(name)
                removed['feedback'] += 1
        return removed

    def rekey(self) -> int:
        """Re-encrypt every object with the current key (after rotating keys)."""
        count = 0
        self._mutate_main(lambda items: None)
        count += 1
        for sub in sorted(set(RECORD_DIRS.values())):
            for name, record in list(self._records(sub)):
                self.backend.write(name, self._encode(name, record))
                count += 1
        for name in self.list_documents():
            doc = self.get_document(name)
            if doc is not None:
                self.backend.write(name, self._encode(name, doc))
                count += 1
        return count


def EncryptedFileStore(directory, cipher) -> EncryptedStore:     # noqa: N802 - kept for callers/tests
    return EncryptedStore(LocalBackend(directory), cipher)


def make_backend(cfg):
    if cfg.store == 's3':
        if not cfg.s3_uri:
            raise ValueError('SIGCARE_TEMPLATE_STORE=s3 needs SIGCARE_TEMPLATE_S3_URI=s3://<bucket>/<prefix>/')
        return S3Backend(cfg.s3_uri, kms_key_id=cfg.s3_kms_key_id, region=cfg.region,
                         feedback_uri=cfg.feedback_s3_uri)
    if cfg.store == 'local':
        return LocalBackend(cfg.store_dir)
    raise ValueError(f'Unknown SIGCARE_TEMPLATE_STORE: {cfg.store!r} (use s3 or local)')


def make_store(cfg) -> Store:
    from .crypto import cipher_from_env
    backend = make_backend(cfg)
    store = EncryptedStore(backend, cipher_from_env(backend))
    store.verify()
    return store
