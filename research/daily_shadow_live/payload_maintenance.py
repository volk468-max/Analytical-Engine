"""Bounded representation-only compaction and externally measured volume capacity."""
import argparse
import gzip
import json

from research.daily_shadow_v3.store import ResearchStore
from .config import identity, dsn, vault_key


def capacity_status(used_bytes=None, total_bytes=None):
    # Database size omits WAL, other databases and temporary files. Only measured
    # usage of the Postgres volume is valid input, never worker filesystem usage.
    if used_bytes is None or total_bytes is None:
        return {"status": "UNKNOWN", "optional_raw_archive_allowed": False}
    if (isinstance(used_bytes, bool) or isinstance(total_bytes, bool)
            or not isinstance(used_bytes, int) or not isinstance(total_bytes, int)
            or total_bytes <= 0 or used_bytes < 0 or used_bytes > total_bytes):
        raise ValueError("INVALID_MEASURED_VOLUME_USAGE")
    fraction = used_bytes / total_bytes
    status = "CRITICAL" if fraction >= .85 else "WARNING" if fraction >= .70 else "OK"
    return {"status": status, "used_pct": fraction * 100,
            "optional_raw_archive_allowed": fraction < .85}


def compact_batch(store, *, apply=False, after_id=None):
    """At most 16 inputs, one transaction per input. Retry uses ciphertext CAS."""
    with store.connect() as connection:
        ids = connection.execute(
            'select id from alpha_research_v3.compaction_candidates(%s)',
            (after_id,),
        ).fetchall()
    result = dict(checked=0, changed=0, candidate_bytes_saved=0, after_id=after_id)
    for (payload_id,) in ids:
        with store.connect() as connection:
            encrypted = connection.execute(
                'select alpha_research_v3.load_payload(%s)', (payload_id,),
            ).fetchone()[0]
            raw = store.cipher.decrypt(bytes(encrypted))
            result['checked'] += 1
            result['after_id'] = str(payload_id)
            if raw.startswith(b'\x1f\x8b'):
                continue
            # Validate old representation and verify exact decrypted bytes before
            # replacing it. No source price or plaintext is printed or exported.
            json.loads(raw)
            compressed = gzip.compress(raw, mtime=0)
            if gzip.decompress(compressed) != raw:
                raise ValueError('COMPACTION_ROUNDTRIP_FAILED')
            replacement = store.cipher.encrypt(compressed)
            if len(replacement) >= len(encrypted):
                continue
            result['candidate_bytes_saved'] += len(encrypted) - len(replacement)
            if apply:
                changed = connection.execute(
                    'select alpha_research_v3.repack_payload(%s,%s,%s)',
                    (payload_id, encrypted, replacement),
                ).fetchone()[0]
                result['changed'] += int(changed)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--after-id')
    parser.add_argument('--volume-used-bytes', type=int)
    parser.add_argument('--volume-total-bytes', type=int)
    args = parser.parse_args()
    capacity = capacity_status(args.volume_used_bytes, args.volume_total_bytes)
    if args.apply and capacity['status'] in ('UNKNOWN', 'CRITICAL'):
        raise ValueError('MEASURED_VOLUME_HEADROOM_REQUIRED_FOR_COMPACTION')
    identity()
    url = dsn()
    result = compact_batch(ResearchStore(url, vault_key(url)),
                           apply=args.apply, after_id=args.after_id)
    result['measured_capacity'] = capacity
    print(json.dumps(result))


if __name__ == '__main__':
    main()
