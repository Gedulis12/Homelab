"""Run with python3 -m unittest discover -s tests -v (kubectl and PyYAML)."""

import subprocess
import unittest
from pathlib import Path

import yaml


APPS = Path(__file__).resolve().parents[1] / 'apps'
OWNERS = {'freshrss': 911, 'observability/grafana': 472, 'wallabag': 65534,
          'media': 1000, 'thelounge': 1000}


class Backups(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = {}
        for app in [*OWNERS, 'linkding', 'actualbudget']:
            rendered = subprocess.check_output(['kubectl', 'kustomize', APPS / app, '--enable-helm'])
            cls.resources[app] = list(yaml.safe_load_all(rendered))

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
