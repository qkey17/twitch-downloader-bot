import shutil
import subprocess
import unittest
from pathlib import Path


class PremiumMiniAppTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node.js required for Mini App checks')
    def test_premium_mini_app(self):
        result = subprocess.run(
            ['node', '--test', str(Path(__file__).with_suffix('.js'))],
            capture_output=True, text=True, encoding='utf-8', timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
