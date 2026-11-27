"""Instrument evidence cannot be repaired by borrowing, guessing or substitution."""

from input.cheminfo import CheminfoCase


class CheminfoRefusalTests(CheminfoCase):

    def test_real_nonproton_spectra_cannot_substitute_an_attached_proton(self):
        self.fixture('zipped/aspirin-1h-processed.zip', 'upload:proton')
        self.one(self.discover('upload:proton'))
        for path, nucleus in (('ibuprofen/processed/carbon.zip', '13C'), ('rb87.zip', '87Rb')):
            with self.subTest(nucleus=nucleus):
                self.fixture('zipped/' + path)
                item = self.one(self.discover(), nucleus=nucleus)
                self.assert_rejected(self.search(selection=self.selection(item)),
                                     nucleus, 'requires 1H spectrum')


    def test_changed_selected_real_data_invalidates_selection_before_inference(self):
        members = self.processed_members('zipped/aspirin-1h-processed.zip')
        self.archive(members)
        item = self.one(self.discover())
        self.archive([(members[0][0], bytes([members[0][1][0] ^ 1]) + members[0][1][1:]), members[1]])
        self.assert_rejected(self.search(selection=self.selection(item)), 'changed')
