"""Synthetic storage regressions, without licensed inputs or live connections."""
import gzip
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet

from research.daily_shadow.core import canonical
from research.daily_shadow_v3.store import ResearchStore
from .payload_maintenance import capacity_status, compact_batch


def store_with_connection():
    store = ResearchStore('unused', Fernet.generate_key())
    connection = MagicMock()
    @contextmanager
    def connect():
        yield connection
    store.connect = connect
    return store, connection


def test_compressed_payload_roundtrip_and_legacy_reader():
    store, connection = store_with_connection()
    payload = {'revision': 'one', 'bars': {'AMD': [{'close': 42}] * 1000}}
    snapshot = SimpleNamespace(private_payload=lambda: payload, revision='one')
    connection.execute.return_value.fetchone.return_value = ('ref',)
    assert store.payload('contract', snapshot, 'expiry') == 'ref'
    encrypted = connection.execute.call_args.args[1][2]
    raw = canonical(payload).encode()
    assert len(encrypted) < len(raw) / 5
    assert gzip.decompress(store.cipher.decrypt(encrypted)) == raw
    for plaintext in (raw, gzip.compress(raw, mtime=0)):
        connection.execute.return_value.fetchone.return_value = (store.cipher.encrypt(plaintext),)
        assert store.private('ref') == payload


def test_compaction_dry_run_apply_and_already_compressed():
    store, connection = store_with_connection()
    raw = canonical({'bars': [1] * 1000}).encode()
    old = store.cipher.encrypt(raw)
    connection.execute.return_value.fetchall.return_value = [('id',)]
    connection.execute.return_value.fetchone.return_value = (old,)
    result = compact_batch(store)
    assert result['changed'] == 0 and result['candidate_bytes_saved'] > 0
    assert not any('repack_payload' in c.args[0] for c in connection.execute.call_args_list)
    def execute(query, parameters):
        result = MagicMock()
        result.fetchall.return_value = [('id',)]
        result.fetchone.return_value = (old,)
        if 'repack_payload' in query:
            assert store.cipher.decrypt(parameters[1]) == gzip.decompress(store.cipher.decrypt(parameters[2]))
            result.fetchone.return_value = (True,)
        return result
    connection.execute.side_effect = execute
    assert compact_batch(store, apply=True)['changed'] == 1
    connection.execute.side_effect = None
    connection.execute.return_value.fetchone.return_value = (store.cipher.encrypt(gzip.compress(raw)),)
    assert compact_batch(store, apply=True)['changed'] == 0


@pytest.mark.parametrize('used,status,allowed', [(69,'OK',True), (70,'WARNING',True), (84,'WARNING',True), (85,'CRITICAL',False)])
def test_measured_volume_thresholds(used, status, allowed):
    result = capacity_status(used, 100)
    assert result['status'] == status
    assert result['optional_raw_archive_allowed'] == allowed


def test_missing_or_invalid_capacity_is_explicit():
    assert capacity_status()['status'] == 'UNKNOWN'
    for used, total in ((-1, 100), (2, 1), (False, 100), (0, 0), (float('nan'), 1)):
        with pytest.raises(ValueError):
            capacity_status(used, total)


@pytest.mark.skipif(not os.environ.get('ALPHA_SHADOW_TEST_DSN'), reason='Disposable PostgreSQL DSN required')
def test_sql_concurrent_dedup_revision_and_bounded_retention():
    import psycopg
    from research.daily_shadow_v3.legal import fixture_permit
    url = os.environ['ALPHA_SHADOW_TEST_DSN']
    info = psycopg.conninfo.conninfo_to_dict(url)
    if info.get('host') not in ('127.0.0.1', 'localhost') or info.get('dbname') != 'alpha_shadow_research':
        raise ValueError('LOCAL_TEST_ONLY')
    store = ResearchStore(url, Fernet.generate_key())
    cid = store.register(fixture_permit())
    expiry = datetime.now(timezone.utc) + timedelta(days=30)
    snapshot = SimpleNamespace(private_payload=lambda: {'test': [1] * 1000}, revision='a' * 64)
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            refs = list(executor.map(lambda _: store.payload(cid, snapshot, expiry), range(4)))
        assert len(set(refs)) == 1
        assert store.private(refs[0]) == snapshot.private_payload()
        snapshot.revision = 'b' * 64
        new_ref = store.payload(cid, snapshot, expiry)
        assert new_ref != refs[0]
        with psycopg.connect(url) as connection:
            # Only self-authored test rows are aged; production is never accessed.
            connection.execute("update alpha_licensed_v3.payloads set archived_at=clock_timestamp()-interval '8 days' where contract_id=%s", (cid,))
        assert store.expire() >= 2
        with psycopg.connect(url) as connection:
            assert connection.execute('select count(*) from alpha_licensed_v3.payloads where contract_id=%s', (cid,)).fetchone()[0] == 0
        # A retry after erasure can recreate the licensed source with a new ID.
        assert store.payload(cid, snapshot, expiry) not in refs
    finally:
        store.offboard(cid)


@pytest.mark.skipif(not os.environ.get('ALPHA_SHADOW_TEST_DSN'), reason='Disposable PostgreSQL DSN required')
def test_pending_original_and_corrected_anchors_survive_until_latest_mature_outcome():
    import psycopg
    from dataclasses import replace
    from research.daily_shadow_v3.test_postgres import DatabaseTests
    fixture = DatabaseTests('runTest')
    fixture.setUp()
    fixture.rows = fixture.rows[:1]
    try:
        fid = fixture.job()[0]
        revised = replace(fixture.snap, revision='c' * 64)
        replacement = fixture.s.payload(fixture.cid, revised, fixture.p.raw_until)
        fixture.s.correction(fixture.key + ':correction', fid, replacement, revised)
        with psycopg.connect(os.environ['ALPHA_SHADOW_TEST_DSN']) as connection:
            connection.execute("update alpha_licensed_v3.payloads set archived_at=clock_timestamp()-interval '8 days' where contract_id=%s", (fixture.cid,))
        fixture.s.expire()
        for ref in (fixture.ref, replacement):
            assert fixture.s.private(ref)['bars'] == fixture.snap.private_payload()['bars']
        body = fixture.body(fid)
        matured = dict(forecast_id=str(fid), status='MATURED', outcome=False,
                       completed_sessions=body['horizon'], last_publication_at=body['horizon_end_at'], reason=None)
        oid = fixture.s.outcome(fixture.key + ':mature', matured)
        fixture.s.outcome(fixture.key + ':unresolved', dict(matured, status='UNRESOLVED', outcome=None,
                           reason='SYNTHETIC_LATE_REVISION', supersedes_id=str(oid)))
        fixture.s.expire()
        assert fixture.s.private(replacement)['bars']
        fixture.s.outcome(fixture.key + ':resolved', matured)
        fixture.s.expire()
        with psycopg.connect(os.environ['ALPHA_SHADOW_TEST_DSN']) as connection:
            assert connection.execute('select count(*) from alpha_licensed_v3.payloads where contract_id=%s', (fixture.cid,)).fetchone()[0] == 0
        assert fixture.s.verify()
    finally:
        fixture.s.offboard(fixture.cid)


@pytest.mark.parametrize('arguments', [[], ['--volume-used-bytes', '85', '--volume-total-bytes', '100']])
def test_apply_compaction_requires_measured_headroom(monkeypatch, arguments):
    from .payload_maintenance import main
    monkeypatch.setattr('sys.argv', ['maintenance', '--apply', *arguments])
    with pytest.raises(ValueError, match='MEASURED_VOLUME_HEADROOM_REQUIRED'):
        main()
