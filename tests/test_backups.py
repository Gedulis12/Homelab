"""Run python3 -B -m unittest discover -s tests -v with kubectl, PyYAML and Docker."""

import io
import shlex
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import yaml


APPS = Path(__file__).resolve().parents[1] / 'apps'
OWNERS = {'freshrss': 911, 'observability/grafana': 472, 'wallabag': 65534,
          'media': 1000, 'thelounge': 1000}
WAL_OWNERS = {'linkding': 33, 'linkding-tasks': 33, 'jellyfin': 1000,
              'prowlarr': 1000, 'radarr': 1000, 'sonarr': 1000}
DATABASES = {
    'actualbudget': 'server-files/account.sqlite',
    'freshrss': 'www/freshrss/data/users/gedas/db.sqlite',
    'grafana': 'grafana.db',
    'jellyfin': 'data/data/jellyfin.db',
    'linkding': 'db.sqlite3',
    'linkding-tasks': 'tasks.sqlite3',
    'pinchflat': 'db/pinchflat.db',
    'prowlarr': 'prowlarr.db',
    'radarr': 'radarr.db',
    'sonarr': 'sonarr.db',
    'wallabag': 'db/wallabag.sqlite',
}


class Backups(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = {}
        cls.helpers = {}
        for app in [*OWNERS, 'linkding', 'actualbudget']:
            rendered = subprocess.check_output(['kubectl', 'kustomize', APPS / app, '--enable-helm'])
            cls.resources[app] = list(yaml.safe_load_all(rendered))
            for resource in cls.resources[app]:
                if resource['kind'] == 'PreBackupPod':
                    name = resource['metadata']['name'].removesuffix('-db-dump')
                    cls.helpers[name] = (app, resource['spec'])

    def test_private_files_are_read_as_the_owner_only_for_backups(self):
        for app, uid in OWNERS.items():
            with self.subTest(app=app):
                schedule, = [r['spec'] for r in self.resources[app] if r['kind'] == 'Schedule']
                context = schedule['backup'].get('podSecurityContext', {})
                self.assertEqual(context.get('runAsUser'), uid)
                self.assertEqual(context.get('runAsGroup'), uid)
                self.assertTrue(context.get('runAsNonRoot'))
                for spec in (schedule, schedule['check'], schedule['prune']):
                    self.assertNotIn('podSecurityContext', spec)

    def test_helpers_follow_writers_and_only_wal_owners_can_create_side_files(self):
        self.assertEqual(self.helpers.keys(), DATABASES.keys())
        for name, (app, helper) in self.helpers.items():
            with self.subTest(helper=name):
                pod = helper['pod']['spec']
                writer = name.removesuffix('-tasks')
                rules = pod.get('affinity', {}).get('podAffinity', {})
                self.assertIn({'topologyKey': 'kubernetes.io/hostname',
                               'labelSelector': {'matchLabels': {'app': writer}}},
                              rules.get('requiredDuringSchedulingIgnoredDuringExecution', []))
                container = pod['containers'][0]
                self.assertEqual(container['name'], name + '-sqlite-dump')
                for mount in container['volumeMounts']:
                    if name in WAL_OWNERS and mount['mountPath'] != '/scripts':
                        self.assertEqual(pod['securityContext']['runAsUser'], WAL_OWNERS[name])
                        self.assertEqual(pod['securityContext']['runAsGroup'], WAL_OWNERS[name])
                        self.assertTrue(pod['securityContext']['runAsNonRoot'])
                    else:
                        self.assertTrue(mount.get('readOnly'))
                claim, = [v['persistentVolumeClaim']['claimName'] for v in pod['volumes']
                          if 'persistentVolumeClaim' in v]
                expected = writer + ('-config' if app == 'media' else '-data')
                self.assertEqual(claim, 'grafana-pvc' if writer == 'grafana' else expected)

    def export(self, name, data):
        app, helper = self.helpers[name]
        pod = helper['pod']['spec']
        container = pod['containers'][0]
        volumes = {v['name']: v for v in pod['volumes']}
        args = ['docker', 'run', '--rm', '--network=none']
        context = pod.get('securityContext', {})
        if 'runAsUser' in context:
            args.extend(['--user', f"{context['runAsUser']}:{context.get('runAsGroup', 0)}"])
        for mount in container['volumeMounts']:
            volume = volumes[mount['name']]
            source = data
            if 'configMap' in volume:
                source = data.parent / 'scripts'
                source.mkdir(exist_ok=True)
                config, = [r for r in self.resources[app] if r['kind'] == 'ConfigMap'
                           and r['metadata']['name'] == volume['configMap']['name']]
                for key, script in config['data'].items():
                    (source / key).write_text(script)
            mode = 'ro' if mount.get('readOnly') else 'rw'
            args.extend(['-v', f"{source}:{mount['mountPath']}:{mode}"])
        shell, *cmd = shlex.split(helper['backupCommand'])
        return subprocess.run([*args, '--entrypoint', shell, container['image'], *cmd],
                              capture_output=True, timeout=60)

    def assert_restores(self, sql):
        self.assertTrue(sql.startswith(b'PRAGMA foreign_keys=OFF;'))
        with closing(sqlite3.connect(':memory:')) as db:
            db.executescript(sql.decode())
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT * FROM t').fetchall(), [(42,)])
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))

    def test_wal_exports_only_committed_rows(self):
        for name, path in DATABASES.items():
            with self.subTest(helper=name), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / 'data'
                source = data / path
                source.parent.mkdir(parents=True)
                if name == 'actualbudget':
                    (data / 'user-files').mkdir()
                with closing(sqlite3.connect(source)) as db:
                    db.execute('PRAGMA journal_mode=WAL')
                    db.executescript('CREATE TABLE t(n); INSERT INTO t VALUES (42);')
                    db.execute('INSERT INTO t VALUES (99)')
                    result = self.export(name, data)
                self.assertEqual(result.returncode, 0, result.stderr)
                if name == 'actualbudget':
                    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode='r:gz') as tar:
                        self.assert_restores(tar.extractfile('./account.sql').read())
                else:
                    self.assert_restores(result.stdout)

    def test_idle_wal_can_recreate_side_files_without_modifying_database(self):
        for name in WAL_OWNERS:
            with self.subTest(helper=name), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / 'data'
                source = data / DATABASES[name]
                source.parent.mkdir(parents=True)
                # Allow the container UID to create side files in this private fixture.
                source.parent.chmod(0o777)
                with closing(sqlite3.connect(source)) as db:
                    db.executescript('PRAGMA journal_mode=WAL; CREATE TABLE t(n); INSERT INTO t VALUES (42);')
                self.assertFalse(Path(str(source) + '-wal').exists())
                before = source.read_bytes()
                result = self.export(name, data)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_restores(result.stdout)
                self.assertEqual(source.read_bytes(), before)

    def test_bad_sources_fail_without_output(self):
        for contents in (None, b'', b'corrupt'):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / 'data'
                data.mkdir()
                if contents is not None:
                    (data / 'db.sqlite3').write_bytes(contents)
                result = self.export('linkding', data)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b'')
                self.assertTrue(result.stderr)

    def test_inconsistent_unique_index_fails_without_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            data.mkdir()
            with closing(sqlite3.connect(data / 'db.sqlite3')) as db:
                # Build an index that violates the standard NOCASE collation on reopen.
                db.create_collation('NOCASE', lambda a, b: (a > b) - (a < b))
                db.executescript("CREATE TABLE t(n TEXT UNIQUE COLLATE NOCASE); INSERT INTO t VALUES ('A'), ('a');")
            result = self.export('linkding', data)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b'')

    def test_database_with_no_application_tables_fails_without_output(self):
        for name in ('linkding', 'actualbudget'):
            with self.subTest(helper=name), tempfile.TemporaryDirectory() as tmp:
                data = Path(tmp) / 'data'
                source = data / DATABASES[name]
                source.parent.mkdir(parents=True)
                (data / 'user-files').mkdir()
                with closing(sqlite3.connect(source)) as db:
                    # Leave a nonempty file with only SQLite's internal sequence table.
                    db.executescript('CREATE TABLE t(n INTEGER PRIMARY KEY AUTOINCREMENT); DROP TABLE t;')
                result = self.export(name, data)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b'')

    def test_actualbudget_archive_is_complete_or_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / 'data'
            users = data / 'user-files'
            users.mkdir(parents=True)
            (data / 'server-files').mkdir()
            (data / '.migrate').write_bytes(b'marker')
            (users / 'budget.blob').write_bytes(b'blob')
            for path in [data / DATABASES['actualbudget'], users / 'budget.sqlite']:
                with closing(sqlite3.connect(path)) as db:
                    db.executescript('CREATE TABLE t(n); INSERT INTO t VALUES (42);')
            result = self.export('actualbudget', data)
            self.assertEqual(result.returncode, 0, result.stderr)
            with tarfile.open(fileobj=io.BytesIO(result.stdout), mode='r:gz') as tar:
                for name in ('account', 'budget'):
                    self.assert_restores(tar.extractfile(f'./{name}.sql').read())
                    copy = Path(tmp) / 'restored.db'
                    copy.write_bytes(tar.extractfile(f'./{name}.sqlite').read())
                    with closing(sqlite3.connect(copy)) as db:
                        self.assertEqual(db.execute('SELECT * FROM t').fetchall(), [(42,)])
                self.assertEqual(tar.extractfile('./budget.blob').read(), b'blob')
                self.assertEqual(tar.extractfile('./.migrate').read(), b'marker')
            (users / 'broken.sqlite').write_bytes(b'corrupt')
            result = self.export('actualbudget', data)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b'')
