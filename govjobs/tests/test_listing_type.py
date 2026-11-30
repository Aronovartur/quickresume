"""Tests for listing-type classification.

The rule the whole module turns on: only an explicit signal counts. A wrong
"inventory" hides a real vacancy behind a filter, which is worse than leaving
an inventory looking like an ordinary posting.
"""
from django.test import SimpleTestCase

from govjobs.services.listing_type import (
    INVENTORY, ONGOING_RECRUITMENT, REGULAR, classify_listing_type,
)


class ClassifyListingTypeTests(SimpleTestCase):
    def test_an_ordinary_posting_is_regular(self):
        self.assertEqual(
            classify_listing_type('Audit Professional', 'Perform ITGC audits.',
                                  'Closing date: 2026-08-30'),
            REGULAR,
        )

    def test_every_shape_the_board_actually_uses_is_an_inventory(self):
        # All of these are live GC Jobs titles. The board sets the word off with
        # a dash, a colon, brackets, or nothing at all, at either end.
        for title in (
            'Civil Aviation Safety Inspector, Airworthiness (Inventory)',
            'Lifeguard - Inventory',
            'Firearms Officer - INVENTORY',
            'MT-02 and MT-03 Meteorologist – Direct Entry INVENTORY',
            'INVENTORY - Maritime Search and Rescue Coordinator',
            'Inventory: Marine Communications and Traffic Services (MCTS)',
            'NU-CHN-03 Occupational Health Nurse Inventory',
            'Visitor Facilities Attendant (Cleaner)--Inventory',
            'Join the Military Spouse Employment Inventory!',
            'Teacher (Stream 1) / Teacher Aide (Stream 2) - Casual Inventory',
        ):
            with self.subTest(title=title):
                self.assertEqual(classify_listing_type(title, '', ''), INVENTORY)

    def test_the_templates_own_sentence_is_an_inventory(self):
        self.assertEqual(
            classify_listing_type(
                'Economist',
                'When you apply to this process, you are not applying for a specific '
                'job, but to an inventory for future vacancies.',
                '',
            ),
            INVENTORY,
        )

    def test_a_job_about_inventory_is_not_an_inventory(self):
        # The distinguishing shape: the word followed directly by the noun it
        # modifies. Filing one of these as a pool would bury a real vacancy.
        for title in ('Inventory Analyst', 'Inventory Control Clerk',
                      'Inventory Management Specialist', 'Inventory Coordinator'):
            with self.subTest(title=title):
                self.assertEqual(
                    classify_listing_type(title, 'Maintain inventory records.',
                                          'Closing date: 2026-09-14'),
                    REGULAR,
                )

    def test_inventory_duties_in_the_description_are_not_a_signal(self):
        # Only the title carries the board's label. A warehouse posting is free
        # to describe inventory work without becoming a pool.
        self.assertEqual(
            classify_listing_type('Warehouse Attendant',
                                  'Maintain inventory and stock levels daily.',
                                  'Closing date: 2026-09-14'),
            REGULAR,
        )

    def test_a_pool_of_qualified_candidates_is_still_a_regular_posting(self):
        # Most federal postings say this in Intent of the process while still
        # advertising specific positions. Treating the phrase as a signal would
        # reclassify most of the board.
        self.assertEqual(
            classify_listing_type(
                'Audit Professional',
                'This process may be used to establish a pool of qualified '
                'candidates to staff similar positions.',
                'Closing date: 2026-08-30',
            ),
            REGULAR,
        )

    def test_ongoing_recruitment_by_name(self):
        self.assertEqual(
            classify_listing_type('ONGOING STUDENT RECRUITMENT', '', 'Closing date: N/A'),
            ONGOING_RECRUITMENT,
        )

    def test_no_closing_date_means_no_dated_competition(self):
        self.assertEqual(
            classify_listing_type('Firefighter', '', 'Closing date: N/A'),
            ONGOING_RECRUITMENT,
        )

    def test_a_missing_closing_field_is_not_the_same_as_no_closing_date(self):
        # An empty string means the scrape did not find the field; only the
        # board actually saying "N/A" means the competition has no deadline.
        self.assertEqual(classify_listing_type('Firefighter', '', ''), REGULAR)

    def test_inventory_outranks_ongoing(self):
        self.assertEqual(
            classify_listing_type('Ongoing recruitment (Inventory)', '', 'Closing date: N/A'),
            INVENTORY,
        )
