import re
from unittest import mock

from tests import base

ALLOWED_TAGS = ['b', 'br', 'ul', 'ol', 'li']


class TestCaseFeatures(base.DriverTest):
    def _assert_valid_tags(self, string):
        matches = re.findall('<[a-z]*>', string)
        for tag in matches:
            self.assertIn(tag[1:-1], ALLOWED_TAGS,
                          'Invalid tag %s found in prompt string' % tag)

    def test_prompts(self):
        self.use_patch(mock.patch('builtins._', create=True,
                                  side_effect=lambda s: s))
        prompts = self.radio.get_prompts()
        for p in ('info', 'experimental', 'pre_download', 'pre_upload'):
            prompt = getattr(prompts, p)
            if prompt is not None:
                self.assertIsInstance(prompt, str)
                self._assert_valid_tags(prompt)
