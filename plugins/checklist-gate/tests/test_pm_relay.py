"""Relaying the user's approval from a PM session: gate-ack --pm-prompt-id, how long an ack lives,
and a session that is a PM itself."""
import unittest

from tests.hook_harness import (
    PM_NAME, PM_SESSION, PUSH_ITEM, REASON, SESSION, SV_NAME, PmHookTestCase, assert_denied,
    assert_passed_silently, assistant_row, bash_call, example_policy, human_row,
    transcript_path_of, write_transcript,
)

DISTANCE = example_policy()['ack_items'][PUSH_ITEM]['max_prompt_distance']
SV2 = 'sv2-sess'
SV2_NAME = 'app-b2'


class _RelayCase(PmHookTestCase):

    def push_denied(self, session_id: str = SESSION) -> None:
        assert_denied(self.gate('git push', session_id), 'git_push_gate')

    def push_passes(self, session_id: str = SESSION) -> None:
        assert_passed_silently(self.run_call(bash_call('git push', session_id)))

    def relay(self, n: int, session_id: str = SESSION) -> str:
        return self.relay_ack(f'--pm-prompt-id {n}', session_id)

    def own(self, n: int, session_id: str = SESSION) -> str:
        return self.relay_ack(f'--prompt-id {n}', session_id)

    def second_sv(self, pm_text: str) -> None:
        """A second SV linked to the PM through a new prompt of the PM."""
        self.live_session(SV2, SV2_NAME)
        n = self.pm_says(pm_text)
        s = self.add_prompt(self.peer_message(self.pm_proc, PM_NAME, '参加して'), SV2)
        output = self.gate_command(
            f'gate-pm join --prompt-id {s} --pm-prompt-id {n}', session_id=SV2
        )
        self.assertIn('accepted', output)


class TestRelay(_RelayCase):

    def setUp(self) -> None:
        super().setUp()
        self.link()

    def test_the_pm_prompt_passes_a_push_once(self):
        n = self.pm_says('push して')
        self.push_denied()
        self.assertIn('acknowledged', self.relay(n))
        self.push_passes()
        self.push_denied()
        self.assertIn('already been used', self.relay(n))

    def test_the_same_pm_prompt_is_usable_once_per_sv(self):
        self.second_sv(f'{SV_NAME} と {SV2_NAME} を SV にして')
        m = self.pm_says('両方 push して')
        for session in (SESSION, SV2):
            with self.subTest(session=session):
                self.push_denied(session)
                self.assertIn('acknowledged', self.relay(m, session))
                self.push_passes(session)

    def test_a_session_without_a_link_is_refused(self):
        self.gate_command('gate-pm leave')
        n = self.pm_says('push して')
        self.push_denied()
        output = self.relay(n)
        self.assertIn('not linked', output)
        self.assertEqual(self.unconsumed(PUSH_ITEM), 0)

    def test_a_prompt_without_the_keyword_is_refused(self):
        n = self.pm_says('進めて')
        self.push_denied()
        self.assertIn('insufficient grounds', self.relay(n))

    def test_a_negated_prompt_is_refused(self):
        n = self.pm_says('push はしないで')
        self.push_denied()
        self.assertIn('insufficient grounds', self.relay(n))

    def test_a_prompt_of_the_sv_session_cannot_be_cited_as_a_pm_prompt(self):
        own = self.add_prompt('push して')
        self.push_denied()
        self.assertIn('not found', self.relay(own))

    def test_a_prompt_of_the_pm_session_cannot_be_cited_as_the_sv_own(self):
        n = self.pm_says('push して')
        self.push_denied()
        self.assertIn('not found', self.own(n))

    def test_a_prompt_of_a_session_that_is_not_the_pm_is_refused(self):
        other = self.add_prompt('push して', 'stranger')
        self.push_denied()
        self.assertIn('not found', self.relay(other))

    def test_messages_in_the_pm_session_do_not_count_toward_the_distance(self):
        n = self.pm_says('push して')
        for i in range(DISTANCE + 4):
            self.add_prompt(self.peer_message(self.sv_proc, SV_NAME, f'報告 {i}'), PM_SESSION)
        self.push_denied()
        self.assertIn('acknowledged', self.relay(n))

    def test_the_users_own_prompts_in_the_pm_session_count_toward_the_distance(self):
        n = self.pm_says('push して')
        for _ in range(DISTANCE):
            self.pm_says('別の話')
        self.push_denied()
        self.assertIn('too old', self.relay(n))

    def test_a_launch_argument_prompt_of_the_pm_is_not_a_grant(self):
        n = self.pm_says('push して', launch_arg=True)
        self.push_denied()
        self.assertEqual(self.unconsumed(PUSH_ITEM), 0)
        self.assertNotIn('acknowledged', self.relay(n))

    def test_the_options_cannot_be_combined(self):
        n = self.pm_says('push して')
        self.push_denied()
        output = self.relay_ack(f'--prompt-id {n} --pm-prompt-id {n}')
        self.assertIn('cannot be used together', output)

    def test_only_user_prompt_match_items_take_the_option(self):
        for item in ('docs_checked', 'commit_ready'):
            with self.subTest(item=item):
                output = self.gate_command(f'gate-ack {item} --pm-prompt-id 1 --reason {REASON}')
                self.assertIn('only for user-prompt-match', output)

    def test_the_option_needs_an_integer(self):
        self.push_denied()
        self.assertIn('must be an integer', self.relay_ack('--pm-prompt-id abc'))

    def test_deny_first_still_applies(self):
        n = self.pm_says('push して')
        self.assertIn('no prior deny', self.relay(n))


class TestRelayedAffirmation(_RelayCase):

    ASK = 'push してよいですか？'

    def setUp(self) -> None:
        super().setUp()
        self.link()
        self.record = transcript_path_of(self.data_dir, PM_SESSION)

    def answer(self, rows: list, record_path=None) -> int:
        write_transcript(self.record, rows)
        return self.pm_says('OK', prompt_uuid='u-ok', transcript_path=record_path or self.record)

    def affirm(self, n: int, quote: str = ASK) -> str:
        self.push_denied()
        return self.relay_ack(f'--pm-prompt-id {n} --affirm "{quote}"')

    def test_a_quote_the_pm_record_shows_is_accepted(self):
        n = self.answer([human_row('p0'), assistant_row(self.ASK), human_row('u-ok')])
        self.assertIn('acknowledged', self.affirm(n))
        self.push_passes()

    def test_a_quote_the_record_does_not_show_is_refused(self):
        n = self.answer([human_row('p0'), assistant_row('別の質問'), human_row('u-ok')])
        self.assertIn('does not show', self.affirm(n))

    def test_a_quote_from_before_the_previous_user_prompt_is_refused(self):
        n = self.answer([
            human_row('p0'), assistant_row(self.ASK), human_row('p1'), assistant_row('x'),
            human_row('u-ok'),
        ])
        self.assertIn('does not show', self.affirm(n))

    def test_a_missing_record_is_refused(self):
        n = self.pm_says('OK', prompt_uuid='u-ok', transcript_path=self.record)
        self.assertIn('does not show', self.affirm(n))

    def test_a_record_path_outside_the_projects_folder_is_refused(self):
        outside = transcript_path_of(self.data_dir, PM_SESSION).replace('/projects/', '/other/')
        write_transcript(outside, [human_row('p0'), assistant_row(self.ASK), human_row('u-ok')])
        n = self.answer([human_row('p0'), assistant_row(self.ASK), human_row('u-ok')], outside)
        self.assertIn('does not show', self.affirm(n))

    def test_a_reply_that_is_not_affirmative_is_refused(self):
        write_transcript(self.record, [human_row('p0'), assistant_row(self.ASK), human_row('u-x')])
        n = self.pm_says('いや', prompt_uuid='u-x', transcript_path=self.record)
        self.assertIn('insufficient grounds', self.affirm(n))

    def test_a_quote_that_does_not_mention_the_keyword_is_refused(self):
        n = self.answer([human_row('p0'), assistant_row('進めますか？'), human_row('u-ok')])
        self.assertIn('insufficient grounds', self.affirm(n, '進めますか？'))


class TestHowLongARelayedAckLives(_RelayCase):
    """A relayed ack must survive new prompts of the SV, and end when the link ends."""

    def setUp(self) -> None:
        super().setUp()
        self.link()

    def test_new_prompts_of_the_sv_do_not_expire_it(self):
        n = self.pm_says('push して')
        self.push_denied()
        self.assertIn('acknowledged', self.relay(n))
        for _ in range(DISTANCE + 2):
            self.add_prompt('別の話')
        self.assertEqual(self.unconsumed(PUSH_ITEM), 1)
        self.push_passes()

    def test_leaving_expires_it(self):
        n = self.pm_says('push して')
        self.push_denied()
        self.relay(n)
        self.gate_command('gate-pm leave')
        self.push_denied()
        self.assertEqual(self.unconsumed(PUSH_ITEM), 0)

    def test_newer_user_prompts_in_the_pm_session_past_the_distance_expire_it(self):
        n = self.pm_says('push して')
        self.push_denied()
        self.relay(n)
        for _ in range(DISTANCE):
            self.pm_says('別の話')
        self.push_denied()
        self.assertEqual(self.unconsumed(PUSH_ITEM), 0)

    def test_messages_in_the_pm_session_do_not_expire_it(self):
        n = self.pm_says('push して')
        self.push_denied()
        self.relay(n)
        for i in range(DISTANCE + 2):
            self.add_prompt(self.peer_message(self.sv_proc, SV_NAME, f'報告 {i}'), PM_SESSION)
        self.push_passes()

    def test_an_ack_citing_a_prompt_of_another_session_expires(self):
        stranger = self.add_prompt('push して', 'stranger')
        self.state.add_ack_if_allowed(SESSION, PUSH_ITEM, 'r', prompt_id=stranger)
        self.push_denied()
        self.assertEqual(self.unconsumed(PUSH_ITEM), 0)

    def test_without_a_link_an_ack_still_expires_when_its_prompt_falls_out_of_the_distance(self):
        self.gate_command('gate-pm leave')
        own = self.add_prompt('push して')
        self.push_denied()
        self.assertIn('acknowledged', self.own(own))
        for _ in range(DISTANCE):
            self.add_prompt('別の話')
        self.push_denied()
        self.assertEqual(self.unconsumed(PUSH_ITEM), 0)


class TestSessionThatIsPmAndSv(_RelayCase):
    """X (the PM session) has its own project and a linked SV Y (the default session)."""

    X = PM_SESSION
    Y = SESSION

    def setUp(self) -> None:
        super().setUp()
        self.link()

    def reports(self, count: int) -> None:
        """Messages from Y arriving in X."""
        for i in range(count):
            self.add_prompt(self.peer_message(self.sv_proc, SV_NAME, f'報告 {i}'), self.X)

    def test_one_prompt_of_x_is_usable_once_by_x_and_once_by_y(self):
        m = self.pm_says('両方 push して')
        self.push_denied(self.X)
        self.assertIn('acknowledged', self.own(m, self.X))
        self.push_passes(self.X)
        self.push_denied(self.Y)
        self.assertIn('acknowledged', self.relay(m, self.Y))
        self.push_passes(self.Y)

    def test_second_uses_are_refused_for_both(self):
        m = self.pm_says('両方 push して')
        for session, ack in ((self.X, self.own), (self.Y, self.relay)):
            self.push_denied(session)
            ack(m, session)
            self.push_passes(session)
            self.push_denied(session)
            self.assertIn('already been used', ack(m, session))

    def test_reports_from_y_do_not_push_the_users_prompt_out_of_x_distance(self):
        m = self.pm_says('push して')
        self.reports(DISTANCE + 3)
        self.push_denied(self.X)
        self.assertIn('acknowledged', self.own(m, self.X))

    def test_reports_from_y_do_not_expire_an_ack_of_x(self):
        m = self.pm_says('push して')
        self.push_denied(self.X)
        self.own(m, self.X)
        self.reports(DISTANCE + 3)
        self.assertEqual(self.unconsumed(PUSH_ITEM, self.X), 1)
        self.push_passes(self.X)

    def test_a_session_that_is_not_a_pm_still_counts_every_prompt(self):
        self.gate_command('gate-pm leave')
        own = self.add_prompt('push して')
        for i in range(DISTANCE):
            self.add_prompt(self.peer_message(self.pm_proc, PM_NAME, f'連絡 {i}'))
        self.push_denied(self.Y)
        self.assertIn('too old', self.own(own, self.Y))

    def test_the_sv_side_keeps_counting_every_prompt_for_itself(self):
        own = self.add_prompt('push して')
        for i in range(DISTANCE):
            self.add_prompt(self.peer_message(self.pm_proc, PM_NAME, f'連絡 {i}'))
        self.push_denied(self.Y)
        self.assertIn('too old', self.own(own, self.Y))

    def test_after_y_leaves_x_counts_every_prompt_again(self):
        m = self.pm_says('push して')
        self.gate_command('gate-pm leave')
        self.reports(DISTANCE)
        self.push_denied(self.X)
        self.assertIn('too old', self.own(m, self.X))

    def test_turning_a_gate_off_counts_every_prompt_even_in_a_pm_session(self):
        m = self.pm_says('git_push_gate のゲートをオフにして')
        self.reports(3)
        call = bash_call(f'gate-toggle off git_push_gate --prompt-id {m}', self.X)
        output = self.gate_command(call['tool_input']['command'], session_id=self.X)
        self.assertIn('not one of the last', output)


if __name__ == '__main__':
    unittest.main()
