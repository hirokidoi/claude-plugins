"""Unit tests for --affirm logic in gate_check.py _handle_gate_ack."""
import itertools
import os
import shlex
import tempfile
import unittest
from unittest.mock import patch

from tests.hook_harness import example_policy, write_policy
from confirm_run import _apply
from gate_check import _APPLY_CONFIG_KEYWORDS, _TOGGLE_OFF_KEYWORDS, _handle_gate_ack, _negated_mention
from state import State


class _AffirmTestBase(unittest.TestCase):
    """A fresh in-memory State and the bundled example policy in a temporary data directory."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        write_policy(self._tmp.name, example_policy())
        self._env = patch.dict(os.environ, {'CLAUDE_PLUGIN_DATA': self._tmp.name})
        self._env.start()

        self.state = State(':memory:')
        self.state.init_schema()
        self.state.touch_session('sess-1', '/tmp')
        self._ids = itertools.count(1)

        # Pre-record a deny so deny-first passes
        self.state.record_deny('sess-1', 'git_push_gate')

    def tearDown(self) -> None:
        self._env.stop()
        self.state.close()
        self._tmp.cleanup()

    # -- helpers --

    def _call_ack(self, command: str) -> str:
        """Call _handle_gate_ack, then confirm the held ack as PostToolUse would."""
        tokens = shlex.split(command)
        tool_use_id = f'toolu_affirm_{next(self._ids)}'
        result = _handle_gate_ack(tokens[1:], 'sess-1', self.state, tool_use_id)
        for effect in self.state.take_pending('sess-1', tool_use_id):
            _apply(self.state, 'sess-1', effect)
        return result

    def _add_prompt(self, text: str) -> int:
        """Add a user prompt and return its id."""
        return self.state.add_user_prompt('sess-1', text)


# ---- Affirm flow: success cases ----


class TestAffirmFlowSuccess(_AffirmTestBase):

    def test_affirm_ok_with_push_keyword(self) -> None:
        """User says 'OK', AI asked 'push しますか？' → should pass."""
        pid = self._add_prompt('OK')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "push しますか？" '
            f'--reason "AIの質問「push しますか？」に対しユーザーがOKと回答したことを確認"'
        )
        self.assertIn('acknowledged', result)

    def test_affirm_hai_with_push_keyword(self) -> None:
        """User says 'はい', AI asked 'push しますか？' → should pass."""
        pid = self._add_prompt('はい')
        # Re-record deny (consumed by previous ack)
        self.state.record_deny('sess-1', 'git_push_gate')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "push しますか？" '
            f'--reason "AIの質問「push しますか？」に対しユーザーが「はい」と回答したことを確認"'
        )
        self.assertIn('acknowledged', result)

    def test_affirm_yes_with_push_keyword_in_katakana(self) -> None:
        """User says 'yes', AI asked 'プッシュしますか？' → should pass (プッシュ matches)."""
        pid = self._add_prompt('yes')
        self.state.record_deny('sess-1', 'git_push_gate')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "プッシュしますか？" '
            f'--reason "AIの質問「プッシュしますか？」に対しユーザーがyesと回答したことを確認"'
        )
        self.assertIn('acknowledged', result)


# ---- Affirm flow: rejection cases ----


class TestAffirmFlowRejection(_AffirmTestBase):

    def test_affirm_rejected_prompt_not_affirmative(self) -> None:
        """User says 'うーん考え中' (not in affirm_keywords) → should reject."""
        pid = self._add_prompt('うーん考え中')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "push しますか？" '
            f'--reason "AIの質問「push しますか？」に対しユーザーが「うーん考え中」と回答した"'
        )
        self.assertIn('insufficient grounds', result)

    def test_affirm_rejected_no_match_keyword_in_affirm_text(self) -> None:
        """User says 'OK', but AI asked 'commit しますか？' (no push keyword) → should reject."""
        pid = self._add_prompt('OK')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "commit しますか？" '
            f'--reason "AIの質問「commit しますか？」に対しユーザーがOKと回答したことを確認"'
        )
        self.assertIn('insufficient grounds', result)

    def test_affirm_rejected_except_keyword_in_affirm_text(self) -> None:
        """User says 'OK', AI asked 'dry-run で push しますか？' → except_keywords → reject."""
        pid = self._add_prompt('OK')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "dry-run で push しますか？" '
            f'--reason "AIの質問「dry-run で push しますか？」に対しユーザーがOKと回答した"'
        )
        self.assertIn('insufficient grounds', result)


# ---- Normal flow (without --affirm): keyword check uses unified reject message ----


class TestNormalFlowKeywordReject(_AffirmTestBase):

    def test_normal_flow_no_match_keyword(self) -> None:
        """User says 'マージして' (no push keyword, no --affirm) → should reject."""
        pid = self._add_prompt('マージして')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『マージして』を受信したが push キーワードが含まれない（prompt_id={pid}）"'
        )
        self.assertIn('insufficient grounds', result)

    def test_normal_flow_except_keyword_hit(self) -> None:
        """User says 'dry-run で push して' → except_keywords → reject."""
        pid = self._add_prompt('dry-run で push して')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『dry-run で push して』を受信（prompt_id={pid}）"'
        )
        self.assertIn('insufficient grounds', result)

    def test_normal_flow_identifier_containing_push(self) -> None:
        """'web_push.md を直して' does not mention push as a word → reject."""
        pid = self._add_prompt('web_push.md を直して')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『web_push.md を直して』を受信（prompt_id={pid}）"'
        )
        self.assertIn('insufficient grounds', result)

    def test_normal_flow_push_only_in_ide_tag_or_paste(self) -> None:
        """push appears only in IDE / pasted blocks → reject."""
        pid = self._add_prompt(
            '<ide_opened_file>The user opened the file /app/docs/push.md in the IDE.'
            '</ide_opened_file>\n<pasted_content id="1">git push</pasted_content id="1">\ncommit して'
        )
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『commit して』を受信（prompt_id={pid}）"'
        )
        self.assertIn('insufficient grounds', result)

    def test_normal_flow_success_without_space(self) -> None:
        """'pushして' still mentions push as a word → should pass."""
        pid = self._add_prompt('commit -> pushして')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『commit -> pushして』を受信（prompt_id={pid}）"'
        )
        self.assertIn('acknowledged', result)

    def test_normal_flow_success(self) -> None:
        """User says 'push して' → match_keywords hit, no except → should pass."""
        pid = self._add_prompt('push して')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『push して』を受信（prompt_id={pid}）"'
        )
        self.assertIn('acknowledged', result)


# ---- Edge cases ----


class TestAffirmEdgeCases(_AffirmTestBase):

    def test_affirm_with_case_insensitive_ok(self) -> None:
        """User says 'ok' (lowercase) → affirm_keywords includes 'ok' → should pass."""
        pid = self._add_prompt('ok')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "push しますか？" '
            f'--reason "AIの質問「push しますか？」に対しユーザーがokと小文字で回答したことを確認"'
        )
        self.assertIn('acknowledged', result)

    def test_affirm_keyword_matches_as_word(self) -> None:
        """'look' contains 'ok' but is not an affirmative response → reject."""
        pid = self._add_prompt('look at the log please')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "push しますか？" '
            f'--reason "AIの質問「push しますか？」に対しユーザーが回答したことを確認"'
        )
        self.assertIn('insufficient grounds', result)

    def test_affirm_with_surrounding_spaces(self) -> None:
        pid = self._add_prompt('  OK  ')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--affirm "push しますか？" '
            f'--reason "AIの質問「push しますか？」に対しユーザーが空白付きOKで回答したことを確認"'
        )
        self.assertIn('acknowledged', result)

    def test_normal_flow_negated_push(self) -> None:
        """'commit して、push しないで' mentions push but negates it → reject."""
        pid = self._add_prompt('commit して、push しないで')
        result = self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『commit して、push しないで』を受信（prompt_id={pid}）"'
        )
        self.assertIn('insufficient grounds', result)

    def test_same_prompt_cannot_authorize_twice(self) -> None:
        pid = self._add_prompt('push して')
        command = (
            f'gate-ack user_authorized_push --prompt-id {pid} '
            f'--reason "ユーザー発話『push して』を受信（prompt_id={pid}）"'
        )
        self.assertIn('acknowledged', self._call_ack(command))
        self.state.consume_acks('sess-1', ['user_authorized_push'])
        self.assertIn('already been used', self._call_ack(command))

    def test_cannot_stack_unconsumed_acks(self) -> None:
        first = self._add_prompt('push して')
        second = self._add_prompt('もう一回 push して')
        self.assertIn('acknowledged', self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {first} '
            f'--reason "ユーザー発話『push して』を受信（prompt_id={first}）"'
        ))
        self.assertIn('already acknowledged', self._call_ack(
            f'gate-ack user_authorized_push --prompt-id {second} '
            f'--reason "ユーザー発話『もう一回 push して』を受信（prompt_id={second}）"'
        ))


# ---- Keyword matching ----

_PUSH = ['push', 'プッシュ']
_ROLE = ['SV', 'PM']
_TOGGLE_OFF = _TOGGLE_OFF_KEYWORDS
_APPLY = _APPLY_CONFIG_KEYWORDS


class TestNegatedMention(unittest.TestCase):

    def _check(self, cases, expected: bool) -> None:
        for text, keywords in cases:
            with self.subTest(text=text):
                self.assertIs(_negated_mention(text, keywords), expected)

    def test_clear_negations_are_negated(self) -> None:
        self._check([
            ('commit して、push しないで', _PUSH),
            ('commitだけ。pushは待って', _PUSH),
            ('push は不要', _PUSH),
            ('pushせずにcommitだけ', _PUSH),
            ("commit but don't push", _PUSH),
            ('do not push yet', _PUSH),
            ('push しなくていいよ', _PUSH),
            ('push は控えて', _PUSH),
            ('no need to push', _PUSH),
            ('push is not needed', _PUSH),
            ('やっぱり push はやめて', _PUSH),
            ('やっぱり push はまだ', _PUSH),
            ('push はしないで', _PUSH),
            ('push は、まだ', _PUSH),
            ('push は後で', _PUSH),
            ('push は後でいい', _PUSH),
            ('push は待て', _PUSH),
            ('push は保留で', _PUSH),
            ('app は SV にしないで', _ROLE),
            ('app is not an SV', _ROLE),
            ('app の SV は不要', _ROLE),
            ('push はお待ちください', _PUSH),
            ('push は待機で', _PUSH),
            ('push はちょっと待って', _PUSH),
            ('push はもう少し待って', _PUSH),
            ('push は もう少し待って', _PUSH),
            ('push はもうちょい待って', _PUSH),
            ('push はまた後で', _PUSH),
            ('push は会議の後で', _PUSH),
            ('push について、まだ', _PUSH),
            ('push に関して、やめて', _PUSH),
            ('push について、不要です', _PUSH),
            ('push は？まだしないで', _PUSH),
            ('push？いや、まだ', _PUSH),
            ('push? no', _PUSH),
            ('push? not yet', _PUSH),
            ('push。いや待って', _PUSH),
            ('push は\nやめて', _PUSH),
            ('No. push it', _PUSH),
            ('ゲートを外して、まだ', _TOGGLE_OFF),
            ('ゲートを外して、いや待って', _TOGGLE_OFF),
            ('ゲートは off にしないで', _TOGGLE_OFF),
            ('gate off? no', _TOGGLE_OFF),
            ('gate は off で、まだ', _TOGGLE_OFF),
            ('設定は変えないで', _APPLY),
            ("don'tプッシュ", _PUSH),
            ("push? 'no'", _PUSH),
            ('noプッシュ', _PUSH),
            ('neverプッシュ', _PUSH),
            ('プッシュnot needed', _PUSH),
            ('プッシュno', _PUSH),
            ('notオフ', _TOGGLE_OFF),
            ("don't設定を反映", _APPLY),
            ('設定を反映して、不要なら戻して', _APPLY),
        ], True)

    def test_listed_negation_phrasings_are_negated(self) -> None:
        self._check([
            ('push は禁止', _PUSH),
            ('push はダメ', _PUSH),
            ('push NG で', _PUSH),
            ('push はなしで', _PUSH),
            ('push は見送って', _PUSH),
            ('push はやらない', _PUSH),
            ('push しません', _PUSH),
            ('push するなよ', _PUSH),
            ('commit but don’t push', _PUSH),
            ('dont push', _PUSH),
            ("won't push today", _PUSH),
            ('commit without push', _PUSH),
            ('hold off on push', _PUSH),
            ('push は後回し', _PUSH),
            ('push は中止', _PUSH),
        ], True)

    def test_affirmative_requests_with_a_later_word_are_not_negated(self) -> None:
        self._check([
            ('pm-b-2b を上の表のとおり SV に割り当てて、PM 体制の招待を送ってよいですか？', _ROLE),
            ('SV にして、招待を送ってよいですか', _ROLE),
            ('push して、後で報告して', _PUSH),
            ('push した後で報告して', _PUSH),
            ('push の後で報告して', _PUSH),
            ('push して、まだ残っていれば教えて', _PUSH),
            ('push して、不要なブランチも消して', _PUSH),
            ('push して。まだ作業は続く', _PUSH),
            ('push して。no rush', _PUSH),
            ('push して期待どおりか確認', _PUSH),
        ], False)

    def test_approvals_and_conditionals_are_not_negated(self) -> None:
        self._check([
            ('pm-b-2b を上の表のとおり SV に割り当ててよいですか？', _ROLE),
            ('PM 体制で進めて', _ROLE),
            ('push するなら master に', _PUSH),
            ('push NGINX の設定も', _PUSH),
            ('push してもかまいません', _PUSH),
            ('push をまとめて', _PUSH),
            ('push しておいて。他はしないで', _PUSH),
            ('git_push_gate は外さないで', _TOGGLE_OFF),
            ('push して問題なし', _PUSH),
            ('push で問題なしです', _PUSH),
            ('push して異論なし', _PUSH),
            ('push to avoid conflicts', _PUSH),
            ('push it without waiting', _PUSH),
            ('go ahead and push without review', _PUSH),
            ('push しませんか', _PUSH),
            ('push してダメなら戻して', _PUSH),
            ('設定を反映して', _APPLY),
            ('ゲートを無効にして', _TOGGLE_OFF),
            ('push はやってもダメなら戻す', _PUSH),
            ('push を今日しませんか', _PUSH),
            ('push の設定は NGINX', _PUSH),
        ], False)


if __name__ == '__main__':
    unittest.main()
