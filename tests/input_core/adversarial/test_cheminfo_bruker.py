"""Scientific failures in the reviewed real Bruker corpus."""

from input_core.cheminfo import CheminfoCase


class CheminfoDiscoveryFailures(CheminfoCase):
    def test_unqualified_real_raw_profiles_are_localized_beside_processed_choices(self):
        for path, member in (
            ('ibuprofen/fid/proton.zip', '1/acqus'),
            ('ibuprofen/fid/carbon.zip', '2/acqus'),
            ('cyclosporin/cyclosporin_1h.zip', 'cyclosporin_1h/1/acqus'),
            ('topspin450.zip', 'topspin450/20/acqus'),
        ):
            with self.subTest(archive=path):
                self.fixture('zipped/' + path)
                facts = self.discover()
                self.assertFalse(facts['complete'])
                self.assertFalse(any(item['kind'] == 'fid' for item in facts['representations']))
                self.assert_issue_mentions(facts, {'upload_ref': 'upload:sample', 'member': member},
                                          'digital-filter', 'unsupported')

    def test_mutated_real_pair_reports_missing_parameters_or_truncated_data(self):
        members = self.processed_members('zipped/aspirin-1h-processed.zip')
        for mutation in ('missing-procs', 'truncated-1r'):
            with self.subTest(mutation=mutation):
                changed = (members[:1] if mutation == 'missing-procs'
                           else [(members[0][0], members[0][1][:-4]), members[1]])
                self.archive(changed)
                facts = self.discover()
                self.assertFalse(facts['complete'])
                self.assertEqual(facts['representations'], [])
                self.assert_issue_mentions(facts, {'upload_ref': 'upload:sample',
                                          'member': '1/pdata/1/1r'},
                                          *('procs', 'unavailable') if mutation == 'missing-procs'
                                          else ('1r', 'incomplete'))

    def test_split_real_pair_cannot_borrow_a_companion_from_another_upload(self):
        data, parameters = self.processed_members('zipped/aspirin-1h-processed.zip')
        self.archive([data], 'upload:data')
        self.archive([parameters], 'upload:parameters')
        self.discover('upload:parameters')
        facts = self.discover('upload:data')
        self.assertFalse(facts['complete'])
        self.assertEqual(facts['representations'], [])
        self.assert_issue_mentions(facts, {'upload_ref': 'upload:data', 'member': data[0]},
                                  'procs', 'unavailable')
