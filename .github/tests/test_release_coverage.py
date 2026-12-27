from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import published_image_suite as suite


class ReleaseCoverageTests(unittest.TestCase):
    def test_full_catalog_keeps_distinct_release_tags_for_same_filename(self):
        client = Mock(base='/fixture')
        client.request.return_value = [
            dict(id=i, tag_name=tag, draft=False, prerelease=False)
            for i, tag in enumerate(('previous', 'current', 'legacy-archived'))
        ]
        client.assets.side_effect = lambda i: {
            'debian12.qcow2': dict(name='debian12.qcow2', state='uploaded', size=100 + i,
                                   updated_at=f'2026-12-0{i + 1}')
        }
        self.assertEqual([a['tag'] for a in suite.published(client)], ['current'])
        full = suite.published(client, all_tags=True)
        rows = suite.matrix(full, 'pve_kvm_images', 'full', 'vm')['include']
        self.assertCountEqual([r['tag'] for r in rows], ['previous', 'current'])
