"""The deny message explains only what the missing items need."""
import os
import unittest

from tests.hook_harness import (
    PLUGIN_DIR, PM_NAME, PM_SESSION, SESSION, HookTestCase, PmHookTestCase, assert_denied,
    example_policy, write_policy,
)

PROMPT_MATCH_MARK = '--prompt-id'
EXIT_ACK_MARK = 'Confirmed absent'


def _ack_line(item: str) -> str:
    return f'gate-ack {item}'


class TestDenyMessageSections(HookTestCase):

    def test_consumable_gate_has_the_absent_ack_and_no_prompt_match_text(self):
        result = self.gate('git commit -m x')
        assert_denied(result, 'commit_ready', EXIT_ACK_MARK)
        self.assertNotIn(PROMPT_MATCH_MARK, result.reason)
        self.assertNotIn('user-prompt-match', result.reason)
        self.assertNotIn('affirm', result.reason)

    def test_prompt_match_gate_explains_prompt_ids_and_has_no_absent_ack(self):
        result = self.gate('git push origin master')
        assert_denied(result, 'user_authorized_push', PROMPT_MATCH_MARK, '--affirm')
        self.assertNotIn(EXIT_ACK_MARK, result.reason)
        self.assertNotIn('genuinely absent', result.reason)

    def test_prompt_match_example_command_carries_the_prompt_id(self):
        result = self.gate('git push')
        self.assertIn(f'{_ack_line("user_authorized_push")} {PROMPT_MATCH_MARK}', result.reason)

    def test_other_ack_example_command_has_no_prompt_id(self):
        result = self.gate('git commit -m x')
        line = next(l for l in result.reason.splitlines() if _ack_line('commit_ready') in l)
        self.assertNotIn(PROMPT_MATCH_MARK, line)

    def test_session_gate_has_the_absent_ack(self):
        result = self.gate_tool('Read', {'file_path': '/repo/src/a.py'})
        assert_denied(result, 'docs_checked', EXIT_ACK_MARK)
        self.assertNotIn(PROMPT_MATCH_MARK, result.reason)

    def test_gate_name_is_shown(self):
        assert_denied(self.gate('git commit -m x'), 'git_commit_gate')
        assert_denied(self.gate('git push'), 'git_push_gate')


class TestMixedRequirements(HookTestCase):

    def make_policy(self) -> dict:
        policy = example_policy()
        policy['gates'].append({
            'name': 'deploy_gate',
            'trigger': {'patterns': ['Bash(deploy *)']},
            'require': ['docs_checked', 'user_authorized_push'],
        })
        return policy

    def test_absent_ack_lists_only_items_that_can_be_absent(self):
        result = self.gate('deploy now')
        assert_denied(result, 'docs_checked', 'user_authorized_push', PROMPT_MATCH_MARK)
        self.assertIn(f'{_ack_line("docs_checked")} --reason "{EXIT_ACK_MARK}', result.reason)
        self.assertNotIn(f'{_ack_line("user_authorized_push")} --reason "{EXIT_ACK_MARK}', result.reason)

    def test_only_missing_items_are_listed(self):
        self.state.add_session_check('sess-1', 'docs_checked', 'read')
        result = self.gate('deploy now')
        assert_denied(result, 'user_authorized_push', PROMPT_MATCH_MARK)
        self.assertNotIn('docs_checked', result.reason)
        self.assertNotIn(EXIT_ACK_MARK, result.reason)


class TestPmSections(PmHookTestCase):
    """Sessions in a PM link get a section for their side of it; others get the plain message."""

    RELAY_MARK = '--pm-prompt-id'
    OWN_MARK = 'linked to this session as their PM'

    def test_a_session_without_a_link_gets_the_plain_message(self):
        before = self.gate('git push').reason
        self.link()
        plain = self.gate('git push', 'plain-session').reason
        self.assertEqual(plain, before)
        self.assertNotIn(self.RELAY_MARK, plain)
        self.assertNotIn(self.OWN_MARK, plain)

    def test_the_sv_side_gets_the_relay_section_with_the_pm_name(self):
        self.link()
        result = self.gate('git push')
        assert_denied(result, self.RELAY_MARK, PM_NAME)
        self.assertNotIn(self.OWN_MARK, result.reason)

    def test_the_pm_side_gets_the_own_section(self):
        self.link()
        result = self.gate('git push', PM_SESSION)
        assert_denied(result, self.OWN_MARK)
        self.assertNotIn(self.RELAY_MARK, result.reason)

    def test_a_session_on_both_sides_gets_the_sv_section_first(self):
        self.link()
        self.state.add_pm_link(PM_SESSION, 'pm-of-pm', 'upper', 'offer', 1, None)
        reason = self.gate('git push', PM_SESSION).reason
        self.assertIn(self.RELAY_MARK, reason)
        self.assertIn(self.OWN_MARK, reason)
        self.assertLess(reason.index(self.RELAY_MARK), reason.index(self.OWN_MARK))

    def test_sections_appear_only_for_gates_with_a_prompt_match_item(self):
        self.link()
        for session in (SESSION, PM_SESSION):
            with self.subTest(session=session):
                reason = self.gate('git commit -m x', session).reason
                self.assertNotIn(self.RELAY_MARK, reason)
                self.assertNotIn(self.OWN_MARK, reason)

    def test_the_sections_do_not_mention_the_pm_mode_rules(self):
        self.link()
        for session in (SESSION, PM_SESSION):
            self.assertNotIn('pm-mode', self.gate('git push', session).reason)

    def test_the_session_context_template_has_no_pm_mode_rules_either(self):
        for name in ('session-context.txt', 'deny-pm-relay.txt', 'deny-pm-own.txt'):
            with open(os.path.join(PLUGIN_DIR, 'templates', name), encoding='utf-8') as f:
                self.assertNotIn('pm-mode', f.read())


class TestHints(HookTestCase):

    def _hint(self, item: str) -> str:
        return example_policy()['ack_items'][item]['hint']

    def test_hint_of_the_missing_item_is_shown(self):
        assert_denied(self.gate('git commit -m x'), self._hint('commit_ready'))
        assert_denied(self.gate('git push'), self._hint('user_authorized_push'))

    def test_hints_of_other_items_are_not_shown(self):
        result = self.gate('git commit -m x')
        self.assertNotIn(self._hint('docs_checked'), result.reason)
        self.assertNotIn(self._hint('user_authorized_push'), result.reason)

    def test_item_without_hint_adds_no_hint_line(self):
        policy = example_policy()
        del policy['ack_items']['commit_ready']['hint']
        write_policy(self.data_dir, policy)
        result = self.gate('git commit -m x')
        assert_denied(result, 'commit_ready')
        self.assertNotIn('commit_ready:', result.reason)


if __name__ == '__main__':
    unittest.main()
