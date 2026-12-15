import copy
import io
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'core.settings')
import django
django.setup()

import openpyxl
from rest_framework.test import APIRequestFactory
from api.odk_views import question_linkage, save_cleaned_export
from api.question_linkage import catalog, preview, validate_groups


def rule(source, existing, action, **fields):
    return {'primary': source, 'existing': existing, 'action': action, **fields}


def relation(*rules, kind='custom'):
    return {'relationship': kind, 'rules': list(rules)}


def group(primary, **linked):
    left = 'one' if len(primary) == 1 else 'many'
    right = 'one' if len(linked) == 1 else 'many'
    return {'type': f'{left}-to-{right}', 'primary': primary, 'linked': linked}


class QuestionLinkageTests(unittest.TestCase):
    def setUp(self):
        self.rows = [{'__id': str(index), 'q5': 1, 'q1': 'low', 'q2': 0, 'q3': 10} for index in range(11)]
        self.snapshot = {
            'rows': self.rows, 'project_id': 99, 'form_id': 'linkage-test',
            'selected_headers': [{'key': key, 'label': key.upper()} for key in ('q5', 'q1', 'q2', 'q3')],
            'survey_codebook': {
                'q5': {'1': 'First', '5': 'Fifth'},
                'q1': {'low': {'score': 1}, 'medium': {'score': 3}, 'high': {'score': 4}},
                'q2': {'0': 'Zero', '5': 'Five', '10': 'Ten'},
                'q3': {'0': 'Zero', '5': 'Five', '10': 'Ten'},
            },
        }
        self.questions = catalog(self.snapshot, self.rows)
        self.edits = [{'row': index, 'question': 'q5', 'value': '5'} for index in range(10)]
        self.factory = APIRequestFactory()

    def test_dynamic_choices_and_percentage_distribution_with_default_keep(self):
        self.assertEqual(self.questions['q5']['choices']['5']['count'], 0)
        self.assertEqual(self.questions['q1']['choices']['medium']['score'], 3)
        mapping = rule('q5', 'low', 'distribute', old='1', new='5', mode='percent', allocations=[
            {'value': 'medium', 'amount': 60}, {'value': 'high', 'amount': 30}, {'value': None, 'amount': 10},
        ])
        groups = [group(['q5'], q1=relation(mapping), q2=relation())]
        original = copy.deepcopy(self.rows)
        rows, changes, distributions = preview(self.rows, self.questions, groups, self.edits)
        self.assertEqual(self.rows, original)
        self.assertEqual(rows[-1], original[-1])
        self.assertEqual([row['q1'] for row in rows], ['medium'] * 6 + ['high'] * 3 + ['low'] * 2)
        self.assertEqual(len(changes), 19)
        self.assertEqual(distributions['q2'][0]['before'], distributions['q2'][0]['after'])
        self.assertEqual(preview(self.rows, self.questions, groups, self.edits)[1], changes)

    def test_count_allocations_and_specific_conditions(self):
        groups = [group(['q5'], q1=relation(
            rule('q5', 'low', 'set', value='high'),
            rule('q5', 'low', 'distribute', old='1', new='5', mode='count',
                 allocations=[{'value': 'medium', 'amount': 3}]),
        ))]
        rows, _, _ = preview(self.rows, self.questions, groups, self.edits)
        self.assertEqual([row['q1'] for row in rows], ['medium'] * 3 + ['low'] * 8)
        with self.assertRaisesRegex(ValueError, 'exceed 2 eligible'):
            preview(self.rows, self.questions, groups, self.edits[:2])

    def test_row_protection_cancels_primary_and_every_other_change_in_that_row(self):
        self.rows[0]['q3'] = 0
        linkage = group(['q5'], q1=relation(rule('q5', 'low', 'set', value='high')), q3=relation())
        linkage['row_protection'] = {'operator': 'OR', 'conditions': [{'question': 'q3', 'values': ['0']}]}
        other = group(['q2'], q3=relation(rule('q2', '0', 'set', value='5')))
        edits = [*self.edits[:2], {'row': 0, 'question': 'q2', 'value': '5'}]
        protected = []
        original = copy.deepcopy(self.rows)
        rows, changes, distributions = preview(self.rows, self.questions, [linkage, other], edits, protected_rows=protected)
        self.assertEqual(rows[0], original[0])
        self.assertIs(rows[0], self.rows[0])
        self.assertEqual((rows[1]['q5'], rows[1]['q1']), ('5', 'high'))
        self.assertFalse(any(change['row'] == 0 for change in changes))
        self.assertEqual(protected[0]['row'], 0)
        self.assertEqual(protected[0]['conditions'][0]['existing'], '0')
        self.assertEqual(self.rows, original)
        self.assertEqual(next(item['after'] for item in distributions['q5'] if item['code'] == '5'), 1)

    def test_protection_replans_percentage_allocations_on_only_eligible_rows(self):
        self.rows[0]['q3'] = 0
        self.rows[1]['q3'] = 0
        linkage = group(['q5'], q1=relation(rule('q5', 'low', 'distribute', mode='percent', allocations=[
            {'value': 'high', 'amount': 50}, {'value': None, 'amount': 50},
        ])), q3=relation())
        linkage['row_protection'] = {'operator': 'OR', 'conditions': [{'question': 'q3', 'values': ['0']}]}
        rows, changes, _ = preview(self.rows, self.questions, [linkage], self.edits)
        self.assertEqual(sum(row['q1'] == 'high' for row in rows), 4)
        self.assertEqual(sum(row['q5'] == '5' for row in rows), 8)
        self.assertFalse(any(change['row'] in (0, 1) for change in changes))

    def test_chained_protection_rolls_back_earlier_changes_and_conflicts(self):
        self.rows[0]['q3'] = 0
        upstream = group(['q5'], q2=relation(rule('q5', '0', 'set', value='5')),
                         q1=relation(rule('q5', 'low', 'set', value='high')))
        downstream = group(['q2'], q3=relation())
        downstream['row_protection'] = {'operator': 'OR', 'conditions': [{'question': 'q3', 'values': ['0']}]}
        protected = []
        rows, changes, _ = preview(self.rows, self.questions, [upstream, downstream], [
            *self.edits[:1], {'row': 0, 'question': 'q1', 'value': 'medium'},
        ], protected_rows=protected)
        self.assertEqual(rows, self.rows)
        self.assertEqual(changes, [])
        self.assertEqual(protected[0]['group'], 2)

    def test_row_protection_and_or_and_validation(self):
        self.rows[0]['q3'] = 0
        linkage = group(['q5'], q1=relation(), q3=relation())
        linkage['row_protection'] = {'operator': 'AND', 'conditions': [
            {'question': 'q1', 'values': ['medium']}, {'question': 'q3', 'values': ['0']},
        ]}
        rows, _, _ = preview(self.rows, self.questions, [linkage], self.edits[:1])
        self.assertEqual(rows[0]['q5'], '5')
        linkage['row_protection']['operator'] = 'OR'
        rows, _, _ = preview(self.rows, self.questions, [linkage], self.edits[:1])
        self.assertEqual(rows[0]['q5'], 1)
        linkage['row_protection']['conditions'][0]['question'] = 'q5'
        with self.assertRaisesRegex(ValueError, 'linked question'):
            validate_groups([linkage], self.questions)

    @patch('api.odk_views._archive_query')
    def test_protected_rows_appear_in_signed_preview_with_source_row(self, query):
        query.return_value.values_list.return_value.first.return_value = self.snapshot
        linkage = group(['q5'], q3=relation())
        linkage['row_protection'] = {'operator': 'OR', 'conditions': [{'question': 'q3', 'values': ['10']}]}
        response = self.api_preview('simulation', [linkage])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['audit']['changes'], [])
        self.assertEqual(response.data['audit']['protected_rows'][0]['source_row'], 1)

    def test_multi_response_conditions_with_and_or_match_same_respondent(self):
        linkage = group(['q5', 'q2'], q1=relation({
            'comparison': 'combined', 'existing': 'low', 'action': 'set', 'value': 'high',
        }), q3=relation({'comparison': 'combined', 'existing': '10', 'action': 'set', 'value': '5'}))
        linkage['comparisons'] = [{
            'id': 'combined', 'operator': 'AND', 'conditions': [
                {'primary': 'q5', 'old': ['1'], 'new': ['1', '5']},
                {'primary': 'q2', 'old': ['0'], 'new': ['5', '10']},
            ],
        }]
        edits = [*self.edits[:2], {'row': 0, 'question': 'q2', 'value': '5'},
                 {'row': 2, 'question': 'q2', 'value': '10'}]
        rows, changes, _ = preview(self.rows, self.questions, [linkage], edits)
        self.assertEqual((rows[0]['q1'], rows[0]['q3']), ('high', '5'))
        self.assertEqual(rows[1]['q1'], 'low')
        self.assertEqual(rows[2]['q1'], 'low')
        linkage['comparisons'][0]['operator'] = 'OR'
        rows, changes, _ = preview(self.rows, self.questions, [linkage], edits)
        self.assertEqual([row['q1'] for row in rows[:4]], ['high', 'high', 'high', 'low'])
        self.assertEqual(sum(change['question'] == 'q1' for change in changes), 3)

    def test_comparison_allocations_are_applied_once_when_both_or_conditions_match(self):
        linkage = group(['q5', 'q2'], q1=relation({
            'comparison': 'either', 'existing': 'low', 'action': 'distribute', 'mode': 'count',
            'allocations': [{'value': 'high', 'amount': 2}],
        }))
        linkage['comparisons'] = [{
            'id': 'either', 'operator': 'OR', 'conditions': [
                {'primary': 'q5', 'old': None, 'new': ['5']},
                {'primary': 'q2', 'old': None, 'new': ['5']},
            ],
        }]
        edits = [*self.edits[:3], *[{'row': index, 'question': 'q2', 'value': '5'} for index in range(3)]]
        rows, _, _ = preview(self.rows, self.questions, [linkage], edits)
        self.assertEqual([row['q1'] for row in rows[:4]], ['high', 'high', 'low', 'low'])

    def test_comparisons_wait_for_chained_primary_changes(self):
        combined = group(['q5', 'q2'], q1=relation({
            'comparison': 'both', 'existing': 'low', 'action': 'set', 'value': 'high',
        }))
        combined['comparisons'] = [{'id': 'both', 'operator': 'AND', 'conditions': [
            {'primary': 'q5', 'old': ['1'], 'new': ['5']},
            {'primary': 'q2', 'old': ['0'], 'new': ['10']},
        ]}]
        groups = [combined, group(['q5'], q2=relation(rule('q5', '0', 'set', value='10')))]
        rows, _, _ = preview(self.rows, self.questions, groups, self.edits[:1])
        self.assertEqual(rows[0]['q1'], 'high')

    def test_multiple_comparison_sets_preserve_specific_overrides_and_reject_conflicts(self):
        linkage = group(['q5'], q1=relation(
            {'comparison': 'general', 'existing': 'low', 'action': 'set', 'value': 'medium'},
            {'comparison': 'specific', 'existing': 'low', 'action': 'set', 'value': 'high'},
        ))
        linkage['comparisons'] = [
            {'id': 'general', 'operator': 'AND', 'conditions': [{'primary': 'q5', 'old': None, 'new': None}]},
            {'id': 'specific', 'operator': 'AND', 'conditions': [{'primary': 'q5', 'old': ['1'], 'new': ['5']}]},
        ]
        rows, _, _ = preview(self.rows, self.questions, [linkage], self.edits[:1])
        self.assertEqual(rows[0]['q1'], 'high')
        linkage['comparisons'][0]['conditions'] = linkage['comparisons'][1]['conditions']
        with self.assertRaisesRegex(ValueError, 'Conflicting'):
            preview(self.rows, self.questions, [linkage], self.edits[:1])

    def test_impossible_and_conditions_and_invalid_response_lists_are_rejected(self):
        linkage = group(['q5'], q1=relation())
        linkage['comparisons'] = [{'id': 'impossible', 'operator': 'AND', 'conditions': [
            {'primary': 'q5', 'old': ['1'], 'new': ['5']},
            {'primary': 'q5', 'old': ['5'], 'new': ['1']},
        ]}]
        with self.assertRaisesRegex(ValueError, 'cannot match'):
            validate_groups([linkage], self.questions)
        linkage['comparisons'][0]['operator'] = 'OR'
        linkage['comparisons'][0]['conditions'][0]['new'] = ['unknown']
        with self.assertRaisesRegex(ValueError, 'Invalid response'):
            validate_groups([linkage], self.questions)

    def test_score_relationships_and_chained_changes(self):
        groups = [
            group(['q5'], q2=relation(rule('q5', '0', 'relationship'), kind='direct'),
                  q3=relation(rule('q5', '10', 'relationship'), kind='inverse')),
            group(['q2'], q1=relation(rule('q2', 'low', 'adjust', amount=2))),
        ]
        rows, _, _ = preview(self.rows, self.questions, groups, self.edits[:1])
        self.assertEqual((rows[0]['q2'], rows[0]['q3'], rows[0]['q1']), ('10', '0', 'medium'))
        groups = [group(['q5'], q2=relation(rule('q5', '0', 'relationship'), kind='score'))]
        rows, _, _ = preview(self.rows, self.questions, groups, self.edits[:1])
        self.assertEqual(rows[0]['q2'], '5')

    def test_many_to_many_and_conflicting_writes(self):
        edits = [*self.edits[:1], {'row': 0, 'question': 'q2', 'value': '5'}]
        groups = [group(['q5', 'q2'], q1=relation(rule('q5', 'low', 'set', value='medium')),
                        q3=relation(rule('q2', '10', 'set', value='5')))]
        rows, _, _ = preview(self.rows, self.questions, groups, edits)
        self.assertEqual((rows[0]['q1'], rows[0]['q3']), ('medium', '5'))
        groups = [group(['q5', 'q2'], q1=relation(
            rule('q5', 'low', 'set', value='medium'), rule('q2', 'low', 'set', value='high'),
        ))]
        with self.assertRaisesRegex(ValueError, 'Conflicting changes.*row 1'):
            preview(self.rows, self.questions, groups, edits)

    def test_validation_rejects_cycles_overlap_invalid_choices_and_percentages(self):
        with self.assertRaisesRegex(ValueError, 'circular'):
            validate_groups([group(['q5'], q1=relation()), group(['q1'], q5=relation())], self.questions)
        for expected, rules in [
            ('Overlapping', [rule('q5', 'low', 'keep', old='1'), rule('q5', 'low', 'keep', new='5')]),
            ('Invalid response', [rule('q5', 'low', 'set', value='missing')]),
            ('add up', [rule('q5', 'low', 'distribute', mode='percent', allocations=[{'value': None, 'amount': 90}])]),
        ]:
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                validate_groups([group(['q5'], q1=relation(*rules))], self.questions)

    def api_preview(self, kind, groups=None):
        return question_linkage(self.factory.post('/', {
            'operation': 'preview', 'rows': self.rows, 'original_indices': list(range(len(self.rows))),
            'kind': kind, 'reason': 'Reviewed questionnaire', 'groups': groups or [], 'edits': self.edits[:1],
        }, format='json'), 'source')

    @patch('api.odk_views._archive_query')
    def test_approval_matches_preview_and_simulation_workbook_is_archived_separately(self, query):
        query.return_value.values_list.return_value.first.return_value = self.snapshot
        groups = [group(['q5'], q2=relation(rule('q5', '0', 'set', value='10')))]
        response = self.api_preview('simulation', groups)
        self.assertEqual(response.status_code, 200, response.data)
        approval = response.data
        # Browser serialization turns integral floating point percentages into integers.
        for distribution in approval['audit']['distributions'].values():
            for option in distribution:
                for field in ('beforePercent', 'afterPercent'):
                    if option[field].is_integer():
                        option[field] = int(option[field])
        amended_rows = [{**self.rows[0], 'q5': '5', 'q2': '10'}, *self.rows[1:]]

        def save(rows):
            return save_cleaned_export(self.factory.post('/', {
                'rows': rows, 'linkage_approvals': [approval],
            }, format='json'), 'source')

        self.assertEqual(save(self.rows).status_code, 400)
        with (
            patch('api.odk_views.load_form_settings', return_value={}),
            patch('api.odk_views.save_form_settings') as settings,
            patch('api.odk_views._save_project_exported_file', return_value='sim-file') as archive,
            redirect_stdout(io.StringIO()),
        ):
            response = save(amended_rows)
        self.assertEqual(response.status_code, 200, getattr(response, 'data', None))
        settings.assert_not_called()
        self.assertFalse(archive.call_args.kwargs['is_cleaned'])
        payload = archive.call_args.kwargs['payload']
        self.assertEqual(payload['rows'], amended_rows)
        self.assertEqual(payload['linkage_source'], 'source')
        self.assertEqual(len(payload['linkage_simulation']['changes']), 2)
        self.assertEqual(self.snapshot['rows'][0]['q5'], 1)
        workbook = openpyxl.load_workbook(io.BytesIO(response.content))
        self.assertEqual(workbook['Database'].cell(2, 2).value, 5)

    @patch('api.odk_views._archive_query')
    def test_correction_requires_evidence_and_approval_against_exact_rows(self, query):
        query.return_value.values_list.return_value.first.return_value = self.snapshot
        approval = self.api_preview('correction').data
        self.assertEqual(approval['audit']['kind'], 'correction')

        def approve(rows):
            return question_linkage(self.factory.post('/', {
                'operation': 'approve', 'approval': approval, 'rows': rows,
            }, format='json'), 'source')

        self.assertEqual(approve(self.rows).status_code, 400)
        amended = [{**self.rows[0], 'q5': '5'}, *self.rows[1:]]
        response = approve(amended)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn('approved_at', response.data['audit'])

        rejection = question_linkage(self.factory.post('/', {
            'operation': 'preview', 'rows': self.rows, 'kind': 'correction', 'reason': '',
        }, format='json'), 'source')
        self.assertEqual(rejection.status_code, 400)
        self.assertIn('evidence', rejection.data['error'])
