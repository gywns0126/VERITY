"""Export public sales-contract receipts for an explicitly selected PUBLIC issuer list.

Run beside the trusted lab reader with python3 -B (or pass --lab-dir). Supply a
checkpointed read-only SQLite snapshot. No collection, lab writes or network.
Registry contains {issuer_id, authority, name}, selected from public issuer
records independently of any portfolio. Only the projected JSON goes to stdout.
Optional --retain takes the last approved filing array to preserve history.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

from build_official_evidence import filings


def export(db, reader, issuers, cutoff, retained):
    registry = {r['issuer_id']:r for r in issuers}
    if len(registry) != len(issuers):
        raise ValueError('ambiguous issuer registry')
    rows = {r['receipt']:r for r in filings(retained,registry)}
    if len(rows) != len(retained):
        raise ValueError('duplicate retained receipt')
    for issuer in issuers:
        if issuer['issuer_id'].startswith('US:'):
            continue
        ticker = issuer['issuer_id'].removeprefix('KR:')
        corp = issuer['authority'].removeprefix('DART:')
        name = issuer['name']
        if (set(issuer) != {'issuer_id','authority','name'} or issuer['issuer_id'] != 'KR:'+ticker or issuer['authority'] != 'DART:'+corp or not re.fullmatch('[0-9]{6}',ticker)
                or not re.fullmatch('[0-9]{8}',corp) or not name):
            raise ValueError('invalid public issuer identity')
        numbers = db.execute('SELECT DISTINCT receipt FROM dart_version WHERE ticker=? AND seen<=? ORDER BY receipt',
                             (ticker,reader.intake.stamp(cutoff)))
        for (receipt,) in numbers:
            item = reader.lookup(db,ticker,receipt,cutoff)
            if not item:
                raise ValueError('ambiguous canonical DART receipt')
            if not item.get('contract'):
                continue
            if item['issuer_name'] != name or item['ticker'] != ticker or item['receipt'] != receipt:
                raise ValueError('DART issuer mismatch')
            wrapper = reader.lookup_main(db,ticker,receipt,cutoff)
            stored = db.execute('SELECT packed FROM dart_blob WHERE sha=?',(item['body_sha256'],)).fetchone()
            if not wrapper or not stored:
                raise ValueError('missing canonical DART body')
            body = gzip.decompress(stored[0])
            if (hashlib.sha256(body).hexdigest() != item['body_sha256'] or
                    hashlib.sha256(wrapper).hexdigest() != item['main_sha256']):
                raise ValueError('DART source fingerprint mismatch')
            ref = dict(name=name,receipt=receipt,ticker=ticker)
            ids = set(re.findall(r"openCorpInfoNew\(\s*'([0-9]{8})'",reader._decode(wrapper)))
            if (ids != {corp} or reader._viewer(wrapper,ref) != (item['body_url'],item['previous_receipt'])
                    or reader._contract(reader._parse(body),ref) != item['contract']):
                raise ValueError('DART document identity mismatch')
            changes = []
            prior = item.get('previous_document')
            corrected = item['status'] == 'correction_table_read'
            if corrected:
                if ((item.get('material_review'),item.get('review_scope'),item.get('effect')) !=
                        ('reviewed','disclosed_contract_correction','context') or not prior):
                    continue
                prev = rows.get(prior['receipt'],{})
                if (prev.get('body_sha256') != prior['body_sha256'] or prev.get('ticker') != ticker
                        or prev.get('url') != prior['url']):
                    raise ValueError('prior document not in public family')
                values = {c['field']:c for c in item['corrections']}
                for label in ('2. 계약내역 - 계약금액(원)','5. 계약기간 - 종료일'):
                    c = values[label]
                    if c['receipt'] != receipt or c['url'] != item['body_url']:
                        raise ValueError('correction citation mismatch')
                    changes.append({k:c[k] for k in ('field','before','after','url','receipt')})
            elif item['status'] != 'body_read' or item['previous_receipt'] or item['corrections']:
                continue
            row = {k:item[k] for k in ('ticker','receipt','url','body_url','body_sha256','observed_at')}
            row.update(issuer_id='KR:'+ticker,issuer_name=name,corrections=changes,
                       filed_on=reader._day(receipt).isoformat(),
                       title=('[기재정정] ' if corrected else '')+'단일판매ㆍ공급계약체결',
                       status='verified_correction_table' if corrected else 'verified_filing')
            if corrected:
                row.update(previous_receipt=prior['receipt'],previous_url=prior['url'])
            old = rows.get(receipt)
            if old and dict(old,observed_at=row['observed_at']) != row:
                raise ValueError('conflicting previously approved receipt')
            rows[receipt] = old or row
    return filings(list(rows.values()), registry)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('db','issuers','lab-dir'):
        p.add_argument('--'+name, type=Path,required=True)
    p.add_argument('--cutoff',required=True)
    p.add_argument('--retain',type=Path)
    args = p.parse_args()
    sys.path.insert(0,str(args.lab_dir.resolve(strict=True)))
    import allsource_dart
    when = datetime.fromisoformat(args.cutoff.replace('Z','+00:00'))
    if not when.tzinfo or when > datetime.now(timezone.utc):
        raise ValueError('invalid cutoff')
    path = args.db.resolve(strict=True)
    wal = Path(str(path)+'-wal')
    if wal.exists() and wal.stat().st_size:
        raise ValueError('use a checkpointed snapshot')
    # immutable=1 prevents even SQLite sidecar writes. Export only stable snapshots.
    stamp = path.stat()
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        data = export(db,allsource_dart,json.loads(args.issuers.read_bytes()),args.cutoff,
                      json.loads(args.retain.read_bytes()) if args.retain else [])
    after = path.stat()
    if (stamp.st_ino,stamp.st_mtime_ns,stamp.st_size) != (after.st_ino,after.st_mtime_ns,after.st_size) or (wal.exists() and wal.stat().st_size):
        raise ValueError('source changed during export')
    if not data:
        raise ValueError('no eligible public contracts')
    print(json.dumps(data,ensure_ascii=False,sort_keys=True,indent=2))


if __name__ == '__main__':
    main()
