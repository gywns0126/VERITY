"""Build the stock-study map's public JSON from approved public inputs only.

The publication job reads filings, policy bindings and the current graph at one
Git revision. A binding is an explicit source review, never an industry match.
Only reviewed issuer edges still present in the same current document revision
are displayed. An unseen issuer or receipt needs no change to this program.
"""
import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

MAIN = 'https://dart.fss.or.kr/dsaf001/main.do?rcpNo='
VIEW = r'https://dart\.fss\.or\.kr/report/viewer\.do\?rcpNo={}&dcmNo=[0-9]{{1,20}}&eleId=0&offset=0&length=0&dtd=(?:HTML|dart[0-9]{{1,2}}\.xsd)'
AMOUNT = '2. 계약내역 - 계약금액(원)'
END = '5. 계약기간 - 종료일'
TITLE = '단일판매ㆍ공급계약체결'
FILING = set('issuer_id ticker issuer_name receipt url body_url body_sha256 observed_at filed_on title status corrections'.split())
POLICY = re.compile(r'https://(?:www\.bis\.gov/(?:media/documents/[a-zA-Z0-9_-]+\.pdf(?:#page=[1-9][0-9]*)?|press-release/[a-z0-9-]+)'
                    r'|www\.motir\.go\.kr/kor/article/ATCL3f49a5a8c/[0-9]+/view'
                    r'|www\.whitehouse\.gov/presidential-actions/[0-9]{4}/[0-9]{2}/[a-z0-9-]+/?)')
SEC = re.compile(r'https://www\.sec\.gov/Archives/edgar/data/([0-9]+)/([0-9]{18})/[A-Za-z0-9_-][A-Za-z0-9._-]*\.html?')
EXPOSURE = 'issuer_id event_id edge_id actor role date url quote source_kind policy_url policy_quote'.split()


def require(test, message):
    if not test:
        raise ValueError(message)


def day(value):
    return date.fromisoformat(value).isoformat() == value


def filings(rows, issuers):
    by_receipt = {}
    for row in rows:
        correction = row['status'] == 'verified_correction_table'
        keys = FILING | ({'previous_receipt', 'previous_url'} if correction else set())
        require(set(row) == keys, 'unexpected filing fields')
        n, ticker, name = row['receipt'], row['ticker'], row['issuer_name']
        require(re.fullmatch('[0-9]{14}', n) and re.fullmatch('[0-9]{6}', ticker)
                and row['issuer_id'] == 'KR:' + ticker and row['url'] == MAIN + n
                and re.fullmatch(VIEW.format(n), row['body_url'])
                and re.fullmatch('[a-f0-9]{64}', row['body_sha256']), 'filing identity')
        require(issuers.get(row['issuer_id'],{}).get('name') == name, 'unknown filing issuer')
        require(isinstance(name,str) and re.fullmatch(r'[\w가-힣㈜ㆍ·&(). -]{1,100}', name)
                and day(row['filed_on']) and row['filed_on'].replace('-', '') == n[:8], 'issuer/date')
        when = datetime.fromisoformat(row['observed_at'].replace('Z','+00:00'))
        require(when.tzinfo and when.astimezone(timezone(timedelta(hours=9))).date().isoformat() >= row['filed_on'],
                'observation predates filing')
        require(row['title'] == ('[기재정정] ' if correction else '') + TITLE
                and isinstance(row['corrections'], list), 'unsupported filing')
        if correction:
            prior = row['previous_receipt']
            require(re.fullmatch('[0-9]{14}', prior) and prior[:8] < n[:8] and row['previous_url'] == MAIN + prior,
                    'invalid previous receipt')
            require([c['field'] for c in row['corrections']] == [AMOUNT, END], 'unsupported correction')
            for c in row['corrections']:
                require(set(c) == {'field','url','receipt','before','after'} and c['receipt'] == n
                        and c['url'] == row['body_url'] and c['before'] != c['after'], 'correction binding')
                for v in (c['before'],c['after']):
                    require(day(v) if c['field'] == END else re.fullmatch(r'(?:[0-9]{1,30}|[0-9]{1,3}(?:,[0-9]{3}){1,9})',v),
                            'invalid public contract value')
        else:
            require(row['status'] == 'verified_filing' and row['corrections'] == [], 'unverified filing')
        require(n not in by_receipt, 'duplicate receipt')
        by_receipt[n] = row
    for r in by_receipt.values():
        if 'previous_receipt' in r:
            prior = by_receipt.get(r['previous_receipt'], {})
            require(prior.get('issuer_id') == r['issuer_id'] and prior.get('issuer_name') == r['issuer_name'],
                    'missing same-issuer prior')
    return sorted(by_receipt.values(), key=lambda r: (r['ticker'],r['receipt']))


def exposures(graph, bindings, public_rows, issuers):
    require(graph['schema'] == 'policy-event-graph-v1', 'invalid policy graph')
    current = {}
    for event in graph['events']:
        for change in event['changes']:
            if not change['current'] or change['kind'] == 'withdrawal':
                continue
            for edge in change['edges']:
                if edge in event['edges']:
                    key = (event['id'],edge['id'],change['revision'])
                    require(key not in current, 'ambiguous revision')
                    current[key] = (change,edge)
    out = []
    seen = set()
    for row in bindings:
        require(set(row) == set(EXPOSURE) | {'revision','authority','scope'}, 'unexpected binding fields')
        key = (row['event_id'],row['edge_id'],row['revision'])
        require(type(row['revision']) is int and row['revision'] > 0 and key not in seen, 'duplicate binding')
        seen.add(key)
        if key not in current:
            continue
        change,edge = current[key]
        issuer = issuers.get(row['issuer_id'],{})
        require(issuer.get('authority') == row['authority'] and issuer.get('name') == row['actor'], 'unbound issuer')
        require(row['source_kind'] == 'issuer_filing' and row['url'] == change['source_key'] == change['url']
                and all(row[k] == edge[k] for k in ('actor','role','url','date')) and day(row['date'])
                and row['quote'] in edge['quote'] and 0 < len(row['quote']) <= 1500, 'issuer passage mismatch')
        require(POLICY.fullmatch(row['policy_url']) and 0 < len(row['policy_quote']) <= 1500
                and row['scope'].strip() and row['scope'] in row['policy_quote']
                and row['scope'] in row['quote'], 'policy citation or scope')
        if row['issuer_id'].startswith('US:'):
            filing = SEC.fullmatch(row['url'])
            require(filing and re.fullmatch(r'US:[A-Z][A-Z0-9.-]{0,9}',row['issuer_id'])
                    and change['source_id'] == 'sec_disclosure' and row['authority'] == 'SEC:CIK'+filing[1]
                    and int(filing[2][:10]) == int(filing[1])
                    and row['authority'] == change['event_ref']['authority'], 'SEC issuer mismatch')
        else:
            require(change['source_id'] == 'dart_disclosure' and any(
                f['issuer_id'] == row['issuer_id'] and f['url'] == row['url'] for f in public_rows)
                and row['authority'] == change['event_ref']['authority'], 'DART issuer mismatch')
        out.append({k:row[k] for k in EXPOSURE})
    return sorted(out,key=lambda r:(r['issuer_id'],r['date'],r['edge_id']))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('filings','bindings','graph','issuers','output'):
        p.add_argument('--'+key, type=Path, required=True)
    args = p.parse_args()
    registry = json.loads(args.issuers.read_bytes())
    issuers = {entry['issuer_id']:entry for entry in registry}
    require(len(issuers) == len(registry), 'duplicate issuer registration')
    rows = filings(json.loads(args.filings.read_bytes()),issuers)
    policies = exposures(json.loads(args.graph.read_bytes()),json.loads(args.bindings.read_bytes()),rows,issuers)
    result = dict(schema='member-map-official-evidence-v1',filings=rows,policy_exposures=policies)
    encoded = (json.dumps(result,ensure_ascii=False,sort_keys=True,separators=(',',':'))+'\n').encode()
    with NamedTemporaryFile(dir=args.output.parent, delete=False) as tmp:
        tmp.write(encoded)
    Path(tmp.name).replace(args.output)


if __name__ == '__main__':
    main()
