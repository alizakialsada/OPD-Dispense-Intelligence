from pathlib import Path
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import json, os, sys, urllib.parse, urllib.request, urllib.error

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / 'data'
META = DATA / 'meta.json'

SUPABASE_URL = (os.getenv('SUPABASE_URL') or '').rstrip('/')
SERVICE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY') or ''

BATCH = 200
WORKERS = 8


def clean(v):
    if v is None:
        return ''
    s = str(v).strip()
    return '' if s.lower() in {'nan', 'none', 'null', '0.0'} else s


def load_meta():
    if not META.exists():
        raise RuntimeError('data/meta.json not found; run process_data.py first')
    return json.loads(META.read_text(encoding='utf-8'))


def write_sync_status(meta, **status):
    meta['patient_master_sync'] = {
        'at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        **status,
    }
    META.write_text(json.dumps(meta, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')


def load_candidates(meta):
    by_mrn = {}
    for name in meta.get('chunks', []):
        p = DATA / name
        if not p.exists():
            continue
        for row in json.loads(p.read_text(encoding='utf-8')):
            mrn = clean(row.get('id') or row.get('mrn'))
            if not mrn:
                continue
            by_mrn[mrn] = {
                'mrn': mrn,
                'patient_name': clean(row.get('name')),
                'national_id': clean(row.get('national_id')),
                'mobile': clean(row.get('mobile')),
                'short_national_address': clean(row.get('national_address') or row.get('short_national_address')),
            }
    return by_mrn


def request(method, path, body=None, prefer=None):
    url = f'{SUPABASE_URL}/rest/v1/{path}'
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    headers = {
        'apikey': SERVICE_KEY,
        'Authorization': f'Bearer {SERVICE_KEY}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }
    if prefer:
        headers['Prefer'] = prefer
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            raw = r.read()
            return json.loads(raw.decode('utf-8')) if raw else None
    except urllib.error.HTTPError as e:
        detail = e.read().decode('utf-8', errors='replace')
        raise RuntimeError(f'Supabase HTTP {e.code}: {detail[:1000]}') from e


def fetch_existing(mrns):
    found = {}
    fields = 'mrn,patient_name,national_id,mobile,short_national_address'
    for i in range(0, len(mrns), BATCH):
        chunk = mrns[i:i+BATCH]
        quoted = ','.join('"' + x.replace('"', '') + '"' for x in chunk)
        query = urllib.parse.urlencode({'select': fields, 'mrn': f'in.({quoted})'})
        rows = request('GET', f'patient_master?{query}') or []
        for row in rows:
            found[clean(row.get('mrn'))] = row
    return found


def insert_new(rows):
    inserted = 0
    for i in range(0, len(rows), BATCH):
        chunk = rows[i:i+BATCH]
        request('POST', 'patient_master?on_conflict=mrn', chunk, 'resolution=ignore-duplicates,return=minimal')
        inserted += len(chunk)
    return inserted


def patch_one(mrn, patch):
    q = urllib.parse.urlencode({'mrn': f'eq.{mrn}'})
    request('PATCH', f'patient_master?{q}', patch, 'return=minimal')
    return mrn


def main():
    meta = load_meta()
    if not SUPABASE_URL or not SERVICE_KEY:
        write_sync_status(meta, status='skipped_missing_secrets', candidates=0, inserted=0, updated=0, unchanged=0)
        print('Patient Master sync skipped: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not configured.')
        return 0

    candidates = load_candidates(meta)
    mrns = sorted(candidates)
    try:
        existing = fetch_existing(mrns)
        new_rows = []
        updates = []
        unchanged = 0

        # SAFETY RULE: existing nonblank values are never overwritten.
        # This script only inserts new MRNs and fills blank patient_master fields.
        # It never reads from or writes to vip_patients, so mobile_override is untouched.
        for mrn in mrns:
            src = candidates[mrn]
            old = existing.get(mrn)
            if old is None:
                new_rows.append({k: v for k, v in src.items() if k == 'mrn' or v})
                continue

            patch = {}
            for field in ('patient_name', 'national_id', 'mobile', 'short_national_address'):
                if not clean(old.get(field)) and clean(src.get(field)):
                    patch[field] = clean(src[field])
            if patch:
                updates.append((mrn, patch))
            else:
                unchanged += 1

        inserted = insert_new(new_rows) if new_rows else 0
        updated = 0
        errors = []
        if updates:
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                futs = {pool.submit(patch_one, mrn, patch): mrn for mrn, patch in updates}
                for fut in as_completed(futs):
                    mrn = futs[fut]
                    try:
                        fut.result(); updated += 1
                    except Exception as e:
                        errors.append(f'{mrn}: {e}')

        status = 'ok' if not errors else 'partial'
        write_sync_status(
            meta,
            status=status,
            candidates=len(candidates),
            existing=len(existing),
            inserted=inserted,
            updated=updated,
            unchanged=unchanged,
            failed=len(errors),
            safety='insert new MRNs + fill blanks only; vip_patients untouched',
        )
        print(json.dumps(meta['patient_master_sync'], indent=2))
        if errors:
            print('Patient Master update errors (first 10):', file=sys.stderr)
            for e in errors[:10]:
                print(e, file=sys.stderr)
            return 1
        return 0
    except Exception as e:
        write_sync_status(meta, status='failed', error=str(e)[:1500])
        print(f'Patient Master sync failed safely: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
