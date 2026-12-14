"""Guard the deployment files for the existing inode and the v1 bootstrap default."""
from pathlib import Path
import unittest

DEPLOY = Path(__file__).resolve().parents[1]


class ResourcePriorityInstallationTests(unittest.TestCase):
    def test_tmpfiles_keeps_the_resource_inode_and_adds_only_the_demand_inode(self):
        rules = (DEPLOY / 'tmpfiles.d/tcd-7tg.conf').read_text().splitlines()
        self.assertEqual([
            ['d', '/run/tcd-7tg', '0750', 'root', 'tcd-7tg', '-'],
            ['f', '/run/tcd-7tg/resource.lock', '0660', 'root', 'tcd-7tg', '-'],
            ['f', '/run/tcd-7tg/tcd-demand.lock', '0660', 'root', 'tcd-7tg', '-'],
        ], [line.split() for line in rules if line and not line.startswith('#')])
        self.assertEqual('TCD_RESOURCE_SLOT=required\n', (DEPLOY / 'resource-slot.example.conf').read_text())

    def test_all_units_require_the_same_policy_file(self):
        for name in ('tdb.service', 'tdb-daily-backup.service', 'tdb-backup-recover.service'):
            with self.subTest(unit=name):
                dropin = DEPLOY / 'systemd' / (name + '.d') / '40-resource-slot.conf'
                self.assertIn('EnvironmentFile=/etc/tdb-resource-slot.conf', dropin.read_text().splitlines())
