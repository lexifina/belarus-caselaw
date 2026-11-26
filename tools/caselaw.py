"""Belarus case law: the court-practice data bank of pravo.by (БД «Судебная практика»): Constitutional Court,
Plenum and Presidium of the Supreme Court, Plenum of the Supreme Economic Court, arbitration courts, practice reviews.
One file and one commit per decision, dated noon Europe/Minsk on the decision day, appended to belarus-caselaw.
EAEU Court and CIS Economic Court items are left out (international courts, not Belarusian).

Reads cl/items.json (built from the ten category listings). Up to 3 requests in flight (pravo.by states no limit).
"""
import concurrent.futures as cf, datetime as dt, gzip, html, json, os, re, subprocess, sys, threading, time
import urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from runner import translit, ts  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent / 'cl'
CACHE = ROOT / 'cache'
REPO = ROOT / 'belarus-caselaw'
LOG = ROOT / 'progress.log'
STATE = ROOT / 'state.json'
UA = 'lexifina-watch/1.0 (+https://lexifina.com/watch; corpus@lexifina.com)'
NF = 0x08000000 if os.name == 'nt' else 0
stop = threading.Event()


def log(msg):
    with open(LOG, 'a', encoding='utf-8') as f:
        f.write(f"{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def fetch(reg):
    p = CACHE / f'{reg}.html.gz'
    if p.exists():
        return gzip.decompress(p.read_bytes()).decode('utf-8')
    if stop.is_set():
        return None
    url = f'https://pravo.by/document/?guid=3871&p0={reg}'
    for wait in (60, 180, 600, None):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept-Encoding': 'gzip'})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
                if r.headers.get('Content-Encoding') == 'gzip':
                    data = gzip.decompress(data)
            break
        except urllib.error.HTTPError as e:
            if e.code == 403:
                stop.set()
                log(f'BLOCKED 403 on {url}; stopping')
                return None
            if e.code in (429, 500, 502, 503, 504) and wait:
                log(f'HTTP {e.code} on {reg}; backing off {wait} s')
                time.sleep(wait)
                continue
            log(f'HTTP {e.code} on {reg}; skipped')
            return None
        except Exception as e:
            if wait:
                time.sleep(wait)
                continue
            log(f'{reg}: {e!r}; skipped')
            return None
    CACHE.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix('.tmp')
    tmp.write_bytes(gzip.compress(data, 6))
    os.replace(tmp, p)
    return data.decode('utf-8')


PARA = re.compile(r'<p class="([^"]*)"[^>]*>(.*?)</p>', re.S)


def text(inner):
    s = re.sub(r'</?(?:span|b|i|font|a)\b[^>]*>', '', inner)
    s = re.sub(r'(\d)\s*<sup[^>]*>\s*(\d+)\s*</sup>', r'\1-\2', s)
    s = re.sub(r'<br\s*/?>', ' ', s)
    s = html.unescape(re.sub(r'<[^>]+>', '', s)).replace('\xa0', ' ')
    s = s.replace('–', '-').replace('—', '-').replace('«', '"').replace('»', '"').replace('“', '"').replace('”', '"')
    return re.sub(r'\s+', ' ', s).strip()


def body_lines(page):
    i = page.find('class="Section1"')
    seg = page[i:] if i >= 0 else page
    out = []
    for cls, raw in PARA.findall(seg):
        if cls.split() and cls.split()[0] in ('err_msg', 'input_err_msg', 'show_unp_phr'):
            continue
        t = text(raw)
        if t:
            out.append(t)
    return out


def folder_of(it):
    org = it['namer_orgp']
    base = 'obzory-sudebnoy-praktiki/' if it['namer'] == 'Обзор судебной практики' else ''
    return base + translit(org)[:90].strip('-')


def git(*args, inp=None):
    r = subprocess.run(['git', '-C', str(REPO), *args], input=inp, capture_output=True, creationflags=NF)
    if r.returncode:
        raise RuntimeError(f'git {args}: {r.stderr.decode(errors="replace")}')
    return r.stdout.decode('utf-8', errors='replace').strip()


def blob(s):
    b = s.encode('utf-8')
    return b'data %d\n' % len(b) + b + b'\n'


def append(commits):
    tip = git('rev-parse', 'refs/heads/main')
    out = bytearray()
    for i, c in enumerate(commits):
        t = ts(c['day'])
        out += b'commit refs/heads/main\n'
        out += f"author {c['author']} <{c['email']}> {t}\n".encode()
        out += f"committer Lexifina <belarus-caselaw@lexifina.com> {t}\n".encode()
        out += blob(c['message'])
        if i == 0:
            out += f'from {tip}\n'.encode()
        out += f"M 100644 inline {c['path']}\n".encode() + blob(c['text'])
        out += b'\n'
    r = subprocess.run(['git', '-C', str(REPO), 'fast-import', '--quiet', '--force'], input=bytes(out),
                       capture_output=True, creationflags=NF)
    if r.returncode:
        raise RuntimeError('fast-import: ' + r.stderr.decode(errors='replace'))


def push():
    for _ in range(3):
        try:
            git('push', 'origin', 'main')
            local, remote = git('rev-parse', 'main'), git('ls-remote', 'origin', 'refs/heads/main').split()[0]
            log(f'PUSHED main {local} (ls-remote {remote}{" OK" if local == remote else " MISMATCH"})')
            return
        except RuntimeError as e:
            log(f'push failed: {e}')
            time.sleep(30)


def main():
    items = json.loads((ROOT / 'items.json').read_text(encoding='utf-8'))
    keep = [it for it in items.values()
            if 'Евразийского' not in it['namer_orgp'] and 'Содружества' not in it['namer_orgp']]
    keep.sort(key=lambda it: (it['DATE_PR']['date'][:10], it['Reg_Num']))
    state = json.loads(STATE.read_text(encoding='utf-8')) if STATE.exists() else {'done': []}
    done = set(state['done'])
    todo = [it for it in keep if it['Reg_Num'] not in done]
    log(f'caselaw start pid {os.getpid()}: {len(keep)} decisions kept, {len(todo)} to do')
    paths = set()
    last_push = time.time()
    batch = []
    with cf.ThreadPoolExecutor(3) as ex:
        for it, page in zip(todo, ex.map(lambda it: fetch(it['Reg_Num']), todo)):
            if stop.is_set() and page is None:
                break
            if not page:
                continue
            lines = body_lines(page)
            if not lines:
                log(f"{it['Reg_Num']}: no text layer; held")
                continue
            day = it['DATE_PR']['date'][:10]
            num = translit(it['NUM_PR'] or it['Reg_Num'])
            path = f"{folder_of(it)}/{day[:4]}/{day}-{num or it['Reg_Num'].lower()}.md"
            if path in paths:
                path = path[:-3] + f"-{it['Reg_Num'].lower()}.md"
            paths.add(path)
            url = f"https://pravo.by/document/?guid=3871&p0={it['Reg_Num']}"
            txt = f"# {it['Akt_Descr']}\n" + ''.join(l + '\n' for l in lines)
            msg = (f"{it['Akt_Descr']}\n\n{it['name']}\n\nKind: court\nDecided: {day}\n"
                   f"Court: {it['namer_orgp']}\nDocument-kind: {it['namer']}\nSource: {url}\n"
                   f"Register-number: {it['Reg_Num']}\n")
            batch.append({'author': it['namer_orgp'][:200], 'email': f"{it['Reg_Num'].lower()}@pravo.by.invalid",
                          'day': day, 'message': msg, 'path': path, 'text': txt, 'reg': it['Reg_Num']})
            if len(batch) >= 200:
                append(batch)
                state['done'] += [b['reg'] for b in batch]
                STATE.write_text(json.dumps(state), encoding='utf-8')
                log(f"{len(state['done'])} decisions committed (to {day})")
                batch = []
                if time.time() - last_push > 900:
                    push()
                    last_push = time.time()
    if batch:
        append(batch)
        state['done'] += [b['reg'] for b in batch]
        STATE.write_text(json.dumps(state), encoding='utf-8')
    log(f"{len(state['done'])} decisions committed")
    push()
    log('caselaw done')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        log(f'FATAL {e!r}')
        raise
