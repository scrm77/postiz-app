"""OVH-only controlled rollout. Run only after documented stage acceptance."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

os.umask(0o077)
project = 'l4162hyamizty2n0eyj0gjxr'
app = 'postiz-' + project
db = 'postgres-' + project
temporal = 'temporal-' + project
root = Path('/var/backups/postiz-upgrade-20261215')
# Candidate digest from the accepted stage run, e.g. ghcr.io/scrm77/postiz-app@sha256:...
candidate = sys.argv[1]
assert candidate.startswith('ghcr.io/scrm77/postiz-app@sha256:')
old_tag = 'ghcr.io/scrm77/postiz-app@sha256:bc4a20fa42f8ea02fd022cb2de8ff41c958fce49092a439330006f4e0b60d7cc'
watchdog = Path('/usr/local/bin/postiz-watchdog.sh')
new_watchdog = root / 'postiz-watchdog.sh'
compose = Path('/data/coolify/services/' + project + '/docker-compose.yml')
cron = Path('/etc/cron.d/postiz-watchdog')

def output(args, **kw):
    return subprocess.check_output(args, text=True, **kw).strip()

def sql(container, user, database, statement):
    return output(['docker', 'exec', '-i', container, 'psql', '-U', user, '-d', database, '-v', 'ON_ERROR_STOP=1', '-Atq'], input=statement)

db_env = dict(v.split('=', 1) for v in json.loads(output(['docker', 'inspect', db]))[0]['Config']['Env'] if '=' in v)
db_user, db_name = db_env['POSTGRES_USER'], db_env.get('POSTGRES_DB', 'postiz-db')
def app_sql(statement):
    return sql(db, db_user, db_name, statement)

def fingerprint():
    # Includes all publication records; never print their contents or credentials.
    # Columns present before and after the upgrade: db push adds new Post columns.
    rows = app_sql('SELECT json_build_array(id, state, content, "publishDate", "deletedAt", "releaseURL", "integrationId", "group", "organizationId")::text FROM "Post" ORDER BY id;')
    return hashlib.sha256(rows.encode()).hexdigest()

def ready():
    try:
        output(['docker', 'exec', app, 'node', '-e', "Promise.all(['http://localhost:3000/auth/can-register','http://localhost:3002/health/status'].map(async u=>{let r=await fetch(u,{signal:AbortSignal.timeout(5000)});if(r.status!==200)throw Error('health')})).catch(()=>process.exit(1))"], stderr=subprocess.DEVNULL, timeout=15)
        for queue in ['main', 'instagram']:
            data = json.loads(output(['docker', 'exec', temporal, 'temporal', 'task-queue', 'describe', '--address', 'temporal:7233', '--task-queue', queue, '--output', 'json'], stderr=subprocess.DEVNULL, timeout=15))
            # Since v2.24 only main runs workflows; provider queues are activity-only.
            need = {'workflow', 'activity'} if queue == 'main' else {'activity'}
            assert need <= {p.get('taskQueueType') for p in data.get('pollers', [])}
        status = output(['curl', '-L', '-sS', '--max-time', '10', '--resolve', 'post.yakovtsev.ru:443:127.0.0.1', '-o', '/dev/null', '-w', '%{http_code}', 'https://post.yakovtsev.ru/auth'])  # the public name points at an external front unreachable from OVH; check the local Coolify proxy
        return status == '200'
    except Exception:
        return False

assert (root / 'stage-accepted.json').exists(), 'No recorded stage acceptance'
assert app_sql('SELECT count(*) FROM "Post" WHERE state=\'QUEUE\' AND "deletedAt" IS NULL;') == '0', 'Queued posts block this rollout'
running = json.loads(output(['docker', 'exec', temporal, 'temporal', 'workflow', 'list', '--address', 'temporal:7233', '--query', 'ExecutionStatus="Running"', '--output', 'json']))
assert not any(x.get('type', {}).get('name', '').lower().startswith('post') for x in running), 'Active publishing workflow'
assert ready(), 'Production baseline is not healthy'
previous = json.loads(output(['docker', 'inspect', app]))[0]
assert previous['Image'] == 'sha256:bc4a20fa42f8ea02fd022cb2de8ff41c958fce49092a439330006f4e0b60d7cc', 'Production changed since audit'
subprocess.run(['docker', 'image', 'inspect', candidate], check=True, stdout=subprocess.DEVNULL)
assert new_watchdog.exists(), 'Updated watchdog not staged'
subprocess.run(['sh', '-n', str(new_watchdog)], check=True)
(root / 'postiz-watchdog.before.sh').write_bytes(watchdog.read_bytes())
record = json.loads(sql('coolify-db', 'coolify', 'coolify', "SELECT row_to_json(t) FROM (SELECT docker_compose_raw,docker_compose FROM services WHERE uuid='" + project + "') t;"))
(root / 'service-before.json').write_text(json.dumps(record))
before = compose.read_text()
assert before.count(old_tag) == 1
assert all(v.count(old_tag) == 1 for v in record.values()), 'Unexpected Coolify source'
(root / 'compose-before.yml').write_text(before)
baseline = fingerprint()
with (root / 'postiz-pre-cutover.dump').open('wb') as f:
    subprocess.run(['docker', 'exec', db, 'pg_dump', '-U', db_user, '-d', db_name, '-Fc'], check=True, stdout=f)

# v2.24+ adds a unique (experimentId,itemId,attempt) to the Mastra-created table;
# Prisma flags it as possible data loss even on an empty table. Do the same change
# by hand so db push runs without --accept-data-loss (any real loss still fails).
assert app_sql('SELECT count(*) FROM mastra_experiment_results;') == '0', 'mastra_experiment_results is not empty'
app_sql('ALTER TABLE mastra_experiment_results ADD COLUMN IF NOT EXISTS attempt integer; CREATE UNIQUE INDEX IF NOT EXISTS idx_experiment_results_exp_item_attempt ON mastra_experiment_results ("experimentId","itemId",attempt);')

def restore_pre_cutover_db():
    # The old image refuses the upgraded schema (db push would drop filled columns),
    # so rollback returns the DB to the dump taken right before the switch.
    subprocess.run(['docker', 'stop', app], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(['docker', 'exec', db, 'dropdb', '-U', db_user, '--force', db_name], check=True)
    subprocess.run(['docker', 'exec', db, 'createdb', '-U', db_user, '-O', db_user, db_name], check=True)
    with (root / 'postiz-pre-cutover.dump').open('rb') as f:
        subprocess.run(['docker', 'exec', '-i', db, 'pg_restore', '-U', db_user, '-d', db_name, '--no-owner', '--no-acl', '--exit-on-error'], check=True, stdin=f, stdout=subprocess.DEVNULL)
    assert fingerprint() == baseline, 'Restored DB differs from pre-cutover baseline'

def write_source(values, text):
    assignments = ','.join(k + "=convert_from(decode('" + base64.b64encode(v.encode()).decode() + "','base64'),'UTF8')" for k,v in values.items())
    sql('coolify-db', 'coolify', 'coolify', 'UPDATE services SET ' + assignments + " WHERE uuid='" + project + "';")
    compose.write_text(text)
    subprocess.run(['docker', 'compose', '-f', str(compose), 'config', '-q'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

start = time.monotonic()
pause = root / 'watchdog-cron-paused'
cron.rename(pause)
try:
    write_source({k:v.replace(old_tag,candidate) for k,v in record.items()}, before.replace(old_tag,candidate))
    with (root / 'rollout.log').open('w') as log:
        subprocess.run(['docker', 'compose', '-f', str(compose), 'up', '-d', '--no-deps', 'postiz'], check=True, stdout=log, stderr=log, timeout=90)
    ok = False
    while time.monotonic() - start < 540:
        if ready():
            ok = True
            break
        time.sleep(5)
    assert ok, 'Candidate did not become healthy within 9 minutes'
    assert fingerprint() == baseline, 'Publication records changed during rollout'
    actual = json.loads(output(['docker', 'inspect', app]))[0]
    assert actual['Config']['Image'] == candidate
    saved = json.loads(sql('coolify-db','coolify','coolify', "SELECT row_to_json(t) FROM (SELECT docker_compose_raw,docker_compose FROM services WHERE uuid='" + project + "') t;"))
    assert all(candidate in v for v in saved.values())
    result = {'status':'deployed', 'image':candidate, 'image_id':actual['Image'], 'seconds_to_verified':round(time.monotonic()-start), 'posts_sha256':baseline}
    watchdog.write_bytes(new_watchdog.read_bytes())
    watchdog.chmod(0o755)
    result['watchdog_sha256'] = hashlib.sha256(watchdog.read_bytes()).hexdigest()
    (root / 'rollout-result.json').write_text(json.dumps(result,indent=2))
    print(json.dumps(result), flush=True)
except Exception as error:
    restore_pre_cutover_db()
    # Restore the exact original Coolify source and compose (pinned old digest).
    write_source(record, before)
    with (root / 'rollback.log').open('w') as log:
        subprocess.run(['docker', 'compose', '-f', str(compose), 'up', '-d', '--no-deps', 'postiz'], stdout=log, stderr=log, timeout=90, check=True)
    while time.monotonic()-start < 900:
        if ready():
            print('Rolled back successfully; candidate rejected: ' + str(error), flush=True)
            raise SystemExit(1)
        time.sleep(5)
    raise RuntimeError('Rollback needs attention') from error
finally:
    pause.rename(cron)
