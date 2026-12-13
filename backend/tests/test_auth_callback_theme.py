"""SSO 回调中间页静态呈现（默认深色双主题，1.6.0）。

只验证静态 HTML 的呈现与原有认证跳转脚本，不触及 ticket 校验、
session、Cookie 名称或任何认证逻辑。
"""

import unittest

from backend.api.auth_router import build_callback_html
from backend.config import get_settings


class CallbackThemeTest(unittest.TestCase):
    def setUp(self):
        self.session_id = 'test-session-abc123'
        self.max_age = 28800
        self.html = build_callback_html(self.session_id, self.max_age)

    def test_default_html_is_dark(self):
        self.assertIn('data-theme="dark"', self.html)
        self.assertIn('class="dark"', self.html)
        self.assertIn('--page: #0b1220', self.html)
        self.assertIn('--ink: #e6edf7', self.html)

    def test_boot_script_reads_theme_key_and_sets_three_flags(self):
        self.assertIn('paddleocr.uiTheme', self.html)
        self.assertIn(
            "String(window.localStorage.getItem('paddleocr.uiTheme')).trim().toLowerCase()",
            self.html,
        )
        self.assertIn("stored === 'light' || stored === 'dark'", self.html)
        self.assertIn("setAttribute('data-theme', theme)", self.html)
        self.assertIn("classList.toggle('dark', theme === 'dark')", self.html)
        self.assertIn('root.style.colorScheme = theme', self.html)

    def test_light_override_branch_exists(self):
        self.assertIn("html[data-theme='light']", self.html)
        self.assertIn('--page: #f5f7fa', self.html)
        self.assertIn('--ink: #16283f', self.html)

    def test_cookie_statement_keeps_session_and_max_age(self):
        cookie_name = get_settings().session_cookie_name
        self.assertIn(
            f'document.cookie = "{cookie_name}={self.session_id}; '
            f'path=/; max-age={self.max_age}; SameSite=Lax";',
            self.html,
        )

    def test_redirect_statement_preserved(self):
        self.assertIn('window.location.href = "/";', self.html)


if __name__ == '__main__':
    unittest.main()
