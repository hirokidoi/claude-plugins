"""gate-pm: joining a PM by invitation or offer, leaving, and the checks that refuse a join."""
import os
import unittest

from tests.hook_harness import (
    PM_NAME, PM_SESSION, SESSION, SV_NAME, PmHookTestCase, assistant_row, attachment_row,
    human_row, peer_row, transcript_path_of, write_policy, write_transcript, example_policy,
)

ASK = f'{SV_NAME} を SV にしてよいですか？'


class _JoinCase(PmHookTestCase):

    def status(self) -> str:
        return self.gate_command('gate-pm status')

    def assertRefused(self, output: str, *parts: str) -> None:
        self.assertTrue('Rejected' in output or 'Error' in output, output)
        for part in parts:
            self.assertIn(part, output)
        self.assertIsNone(self.state.get_active_pm_link(SESSION))


class TestInvitation(_JoinCase):

    def test_naming_join_takes_effect_only_after_the_command_ran(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        args = f'--prompt-id {s} --pm-prompt-id {n}'
        output = self.join(args, confirm=False)
        self.assertIn('accepted', output)
        self.assertIn('no PM link', self.status())
        self.assertIn('accepted', self.join(args))
        link = self.state.get_active_pm_link(SESSION)
        self.assertEqual((link.pm_session_id, link.pm_name, link.via), (PM_SESSION, PM_NAME, 'invite'))
        self.assertEqual((link.sv_prompt_id, link.pm_prompt_id), (s, n))
        status = self.status()
        self.assertIn(PM_NAME, status)
        self.assertIn(PM_SESSION, status)

    def test_the_role_word_may_be_pm_side_wording_too(self):
        n = self.pm_says(f'{SV_NAME} は SV としてお願い')
        s = self.invitation()
        self.assertIn('accepted', self.join(f'--prompt-id {s} --pm-prompt-id {n}'))

    def test_the_name_must_be_a_whole_word(self):
        n = self.pm_says(f'{SV_NAME}a を SV にして')
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'does not ground')

    def test_prompt_without_the_name_is_refused(self):
        n = self.pm_says('SV を決めた')
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'does not ground')

    def test_prompt_without_a_role_word_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を担当にして')
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'does not ground')

    def test_a_negated_role_word_is_refused(self):
        for text in (f'{SV_NAME} は SV にしないで', f"{SV_NAME} is not an SV", f'{SV_NAME} の SV は不要'):
            with self.subTest(text=text):
                n = self.pm_says(text)
                s = self.invitation()
                self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'does not ground')

    def test_pm_prompt_that_is_only_a_message_from_another_session_is_refused(self):
        n = self.add_prompt(
            self.peer_message(self.sv_proc, SV_NAME, f'{SV_NAME} を SV にして'), PM_SESSION
        )
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'last')

    def test_pm_prompt_passed_as_a_launch_argument_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして', launch_arg=True)
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'last')

    def test_pm_prompt_outside_the_recent_user_prompts_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        for _ in range(3):
            self.pm_says('別件')
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'last')

    def test_messages_arriving_in_the_pm_session_do_not_push_the_prompt_out(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        for i in range(6):
            self.add_prompt(self.peer_message(self.sv_proc, SV_NAME, f'報告 {i}'), PM_SESSION)
        s = self.invitation()
        self.assertIn('accepted', self.join(f'--prompt-id {s} --pm-prompt-id {n}'))

    def test_prompt_of_another_session_cannot_be_cited_as_the_pm_prompt(self):
        other = self.add_prompt(f'{SV_NAME} を SV にして', 'stranger')
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {other}'), 'last')

    def test_sv_prompt_that_is_not_a_message_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.add_prompt(f'PM は {PM_NAME}')
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'not a message')

    def test_sv_prompt_outside_the_recent_prompts_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        for _ in range(3):
            self.add_prompt('別件')
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'last')

    def test_sender_without_a_session_entry_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.add_prompt(self.peer_message(self.pm_proc, PM_NAME, 'x').replace(
            f'{self.pm_proc.pid}.sock', '999999.sock'))
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'sender')

    def test_socket_path_that_differs_from_the_entry_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.add_prompt(self.peer_message(self.pm_proc, PM_NAME, 'x').replace(
            '/sockets/', '/elsewhere/'))
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'sender')

    def test_from_name_that_differs_from_the_entry_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.add_prompt(self.peer_message(self.pm_proc, 'someone-else', 'x'))
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'sender')

    def test_sender_whose_process_has_ended_is_refused(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        self.pm_proc.kill()
        self.pm_proc.wait()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'sender')

    def test_a_session_cannot_invite_itself(self):
        n = self.add_prompt(f'{SV_NAME} を SV にして')
        s = self.add_prompt(self.peer_message(self.sv_proc, SV_NAME, 'x'))
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'own PM')

    def test_session_missing_from_the_registry_is_refused(self):
        os.remove(os.path.join(self.config_dir, 'sessions', f'{self.sv_proc.pid}.json'))
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-prompt-id {n}'), 'registry')

    def test_the_same_prompts_cannot_join_again_after_leaving(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        args = f'--prompt-id {s} --pm-prompt-id {n}'
        self.assertIn('accepted', self.join(args))
        self.assertIn('left', self.gate_command('gate-pm leave'))
        self.assertRefused(self.join(args), 'already been used')
        s2 = self.invitation('もう一度')
        self.assertRefused(self.join(f'--prompt-id {s2} --pm-prompt-id {n}'), 'already been used')

    def test_a_fresh_prompt_after_leaving_joins_again(self):
        self.link()
        self.gate_command('gate-pm leave')
        self.assertIsNone(self.state.get_active_pm_link(SESSION))
        self.link()

    def test_options_must_fit_one_form(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        for args in (
            f'--pm-prompt-id {n}', f'--prompt-id {s}', f'--prompt-id {s} --pm-prompt-id x',
            f'--prompt-id {s} --pm-prompt-id {n} --pm-name {PM_NAME}',
            f'--prompt-id {s} --pm-name {PM_NAME} --affirm ask',
        ):
            with self.subTest(args=args):
                self.assertRefused(self.join(args), 'Error')

    def test_without_a_tool_use_id_nothing_is_held(self):
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        call = {
            'session_id': SESSION, 'tool_name': 'Bash',
            'tool_input': {'command': f'gate-pm join --prompt-id {s} --pm-prompt-id {n}'},
        }
        result = self.gate(call)
        self.assertIn('tool_use_id', result.hook['updatedInput']['command'])
        self.assertIsNone(self.state.get_active_pm_link(SESSION))

    def test_a_new_pm_replaces_the_old_one_and_the_record_stays(self):
        self.link()
        second = self.live_session('pm2-sess', 'app-pm2')
        n = self.add_prompt(f'{SV_NAME} を SV にして', 'pm2-sess')
        s = self.add_prompt(self.peer_message(second, 'app-pm2', '参加して'))
        self.assertIn('accepted', self.join(f'--prompt-id {s} --pm-prompt-id {n}'))
        self.assertEqual(self.state.get_active_pm_link(SESSION).pm_session_id, 'pm2-sess')
        count = self.state._get_conn().execute('SELECT COUNT(*) FROM pm_links').fetchone()[0]
        self.assertEqual(count, 2)


class TestOffer(_JoinCase):

    def offer(self, text: str = f'PM 体制にする。PM は {PM_NAME}') -> int:
        return self.add_prompt(text)

    def test_user_text_naming_a_role_and_the_pm_joins(self):
        s = self.offer()
        output = self.join(f'--prompt-id {s} --pm-name {PM_NAME}')
        self.assertIn('accepted', output)
        link = self.state.get_active_pm_link(SESSION)
        self.assertEqual((link.via, link.pm_session_id, link.pm_prompt_id), ('offer', PM_SESSION, None))

    def test_a_name_shared_by_two_sessions_is_refused(self):
        self.live_session('twin-sess', PM_NAME)
        s = self.offer()
        self.assertRefused(self.join(f'--prompt-id {s} --pm-name {PM_NAME}'), '2 live sessions')

    def test_a_name_nobody_has_is_refused(self):
        s = self.offer('PM 体制にする。PM は nobody')
        self.assertRefused(self.join(f'--prompt-id {s} --pm-name nobody'), '0 live sessions')

    def test_a_message_from_another_session_cannot_ground_an_offer(self):
        s = self.add_prompt(self.peer_message(self.pm_proc, PM_NAME, f'PM 体制にする。PM は {PM_NAME}'))
        self.assertRefused(self.join(f'--prompt-id {s} --pm-name {PM_NAME}'), 'typed')

    def test_a_launch_argument_cannot_ground_an_offer(self):
        s = self.add_prompt(f'PM 体制にする。PM は {PM_NAME}', launch_arg=True)
        self.assertRefused(self.join(f'--prompt-id {s} --pm-name {PM_NAME}'), 'typed')

    def test_text_without_the_pm_name_or_a_role_is_refused(self):
        for text in ('PM 体制にする', f'{PM_NAME} にする', f'SV の件。PM は {PM_NAME}a', f'PM 体制はやめる。PM は {PM_NAME}'):
            with self.subTest(text=text):
                s = self.offer(text)
                self.assertRefused(self.join(f'--prompt-id {s} --pm-name {PM_NAME}'), 'does not name')

    def test_the_session_itself_cannot_be_the_pm(self):
        s = self.offer(f'PM 体制にする。PM は {SV_NAME}')
        self.assertRefused(self.join(f'--prompt-id {s} --pm-name {SV_NAME}'), 'own PM')

    def test_the_prompt_cannot_be_reused_after_leaving(self):
        s = self.offer()
        self.assertIn('accepted', self.join(f'--prompt-id {s} --pm-name {PM_NAME}'))
        self.gate_command('gate-pm leave')
        self.assertRefused(self.join(f'--prompt-id {s} --pm-name {PM_NAME}'), 'already been used')

    def test_prompt_outside_the_recent_prompts_is_refused(self):
        s = self.offer()
        for _ in range(3):
            self.add_prompt('別件')
        self.assertRefused(self.join(f'--prompt-id {s} --pm-name {PM_NAME}'), 'last')


class TestAffirmedInvitation(_JoinCase):
    """The PM asks, the user answers OK: the PM session's record must show the question."""

    def setUp(self) -> None:
        super().setUp()
        self.record = transcript_path_of(self.data_dir, PM_SESSION)

    def answer(self, rows: list, ok_uuid: str = 'u-ok', record_path=None, raw_lines=None) -> int:
        write_transcript(self.record, rows, raw_lines)
        return self.pm_says('OK', prompt_uuid=ok_uuid, transcript_path=record_path or self.record)

    def join_with(self, n: int, quote: str = ASK) -> str:
        s = self.invitation()
        return self.join(f'--prompt-id {s} --pm-prompt-id {n} --affirm "{quote}"')

    def test_the_question_between_the_previous_prompt_and_ok_grounds_the_join(self):
        n = self.answer([human_row('p0'), assistant_row(f'割り当て表:\n{ASK}'), human_row('u-ok')])
        self.assertIn('accepted', self.join_with(n))

    def test_a_question_that_assigns_the_sv_and_then_mentions_the_invitation_grounds_the_join(self):
        ask = f'{SV_NAME} を上の表のとおり SV に割り当てて、PM 体制の招待を送ってよいですか？'
        n = self.answer([human_row('p0'), assistant_row(ask), human_row('u-ok')])
        self.assertIn('accepted', self.join_with(n, ask))

    def test_the_quote_is_compared_without_spaces_and_case(self):
        n = self.answer([human_row('p0'), assistant_row(f'{SV_NAME.upper()} を  SV にして よいですか？'), human_row('u-ok')])
        self.assertIn('accepted', self.join_with(n, ASK))

    def test_a_message_turn_between_the_question_and_ok_does_not_break_it(self):
        n = self.answer([
            human_row('p0'), assistant_row(ASK), peer_row('p1'), assistant_row('報告を受けた'),
            human_row('u-ok'),
        ])
        self.assertIn('accepted', self.join_with(n))

    def test_a_question_before_the_users_previous_prompt_is_out_of_range(self):
        n = self.answer([
            human_row('p0'), assistant_row(ASK), human_row('p1'), assistant_row('別の話'),
            human_row('u-ok'),
        ])
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_a_prompt_typed_while_working_after_the_question_breaks_it(self):
        n = self.answer([
            human_row('p0'), assistant_row(ASK), attachment_row('queued_command', 'human'),
            human_row('u-ok'),
        ])
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_an_ok_recorded_only_as_a_queued_prompt_is_refused(self):
        n = self.answer([
            human_row('p0'), assistant_row(ASK), attachment_row('queued_command', 'human'),
        ])
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_a_record_outside_projects_is_refused(self):
        outside = os.path.join(self.data_dir, 'elsewhere', f'{PM_SESSION}.jsonl')
        write_transcript(outside, [human_row('p0'), assistant_row(ASK), human_row('u-ok')])
        n = self.answer([human_row('p0'), assistant_row(ASK), human_row('u-ok')], record_path=outside)
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_a_record_not_named_after_the_session_is_refused(self):
        wrong = os.path.join(os.path.dirname(self.record), 'other-session.jsonl')
        write_transcript(wrong, [human_row('p0'), assistant_row(ASK), human_row('u-ok')])
        n = self.answer([human_row('p0'), assistant_row(ASK), human_row('u-ok')], record_path=wrong)
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_a_record_that_leaves_projects_through_a_link_is_refused(self):
        outside = os.path.join(self.data_dir, 'elsewhere', f'{PM_SESSION}.jsonl')
        write_transcript(outside, [human_row('p0'), assistant_row(ASK), human_row('u-ok')])
        os.makedirs(os.path.dirname(self.record), exist_ok=True)
        os.symlink(outside, self.record)
        n = self.pm_says('OK', prompt_uuid='u-ok', transcript_path=self.record)
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_a_missing_or_broken_record_is_refused(self):
        n = self.pm_says('OK', prompt_uuid='u-ok', transcript_path=self.record)
        self.assertRefused(self.join_with(n), 'does not ground')
        n = self.answer([human_row('p0')], raw_lines=['{broken'])
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_an_ok_without_a_prompt_uuid_or_record_path_is_refused(self):
        write_transcript(self.record, [human_row('p0'), assistant_row(ASK), human_row('u-ok')])
        for record in ({'transcript_path': self.record}, {'prompt_uuid': 'u-ok'}):
            with self.subTest(record=sorted(record)):
                self.state._get_conn().execute('UPDATE sessions SET transcript_path = NULL')
                self.state._get_conn().commit()
                n = self.pm_says('OK', **record)
                self.assertRefused(self.join_with(n), 'does not ground')

    def test_a_question_that_does_not_name_the_sv_is_refused(self):
        n = self.answer([human_row('p0'), assistant_row('SV を決めてよいですか？'), human_row('u-ok')])
        self.assertRefused(self.join_with(n, 'SV を決めてよいですか？'), 'does not ground')

    def test_a_quote_the_record_does_not_contain_is_refused(self):
        n = self.answer([human_row('p0'), assistant_row('別の質問'), human_row('u-ok')])
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_a_reply_that_is_not_affirmative_is_refused(self):
        write_transcript(self.record, [human_row('p0'), assistant_row(ASK), human_row('u-no')])
        n = self.pm_says('やっぱり別で', prompt_uuid='u-no', transcript_path=self.record)
        self.assertRefused(self.join_with(n), 'does not ground')

    def test_affirm_is_refused_when_the_policy_has_no_affirm_keywords(self):
        policy = example_policy()
        policy['affirm_keywords'] = []
        write_policy(self.data_dir, policy)
        n = self.answer([human_row('p0'), assistant_row(ASK), human_row('u-ok')])
        self.assertRefused(self.join_with(n), 'affirm_keywords')

    def test_affirm_works_without_a_valid_policy_only_through_naming(self):
        write_policy(self.data_dir, '{broken')
        n = self.pm_says(f'{SV_NAME} を SV にして')
        s = self.invitation()
        self.assertIn('accepted', self.join(f'--prompt-id {s} --pm-prompt-id {n}'))


class TestLeaveAndStatus(_JoinCase):

    def test_leave_ends_the_link_at_once(self):
        self.link()
        self.assertIn('left', self.gate_command('gate-pm leave'))
        self.assertIsNone(self.state.get_active_pm_link(SESSION))
        self.assertIn('no PM link', self.gate_command('gate-pm leave'))

    def test_status_names_the_pm_and_tells_a_pm_session_it_has_sessions_linked(self):
        self.assertIn('no PM link', self.status())
        self.link()
        self.assertIn(PM_NAME, self.status())
        pm_status = self.gate_command('gate-pm status', session_id=PM_SESSION)
        self.assertIn('linked to this session', pm_status)

    def test_unknown_subcommand_and_stray_options_are_errors(self):
        for command in ('gate-pm', 'gate-pm bogus', 'gate-pm leave --prompt-id 1', 'gate-pm status x y'):
            with self.subTest(command=command):
                self.assertIn('Error', self.gate_command(command))

    def test_a_policy_is_not_needed_for_leave_and_status(self):
        self.link()
        os.remove(os.path.join(self.data_dir, 'policy.json'))
        self.assertIn(PM_NAME, self.status())
        self.assertIn('left', self.gate_command('gate-pm leave'))


if __name__ == '__main__':
    unittest.main()
