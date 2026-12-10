"""找架终端：整句连录、单灯取号、幂等重试与撤架后的凭号回看。"""
import tracemalloc

from domain.fragment import normalize_utterance, rank
from runtime.storage import transaction
from tests.base import ScenarioCase


class NormalizeUtteranceTests(ScenarioCase):
    def test_whole_phrase_repeats_one_to_four_collapse(self):
        once = "map room"
        for repeats in range(1, 5):
            with self.subTest(repeats=repeats):
                self.assertEqual(normalize_utterance(once + (" " + once) * (repeats - 1)), once)

    def test_non_periodic_utterance_keeps_every_word(self):
        self.assertEqual(normalize_utterance("map room map shelf"), "map room map shelf")

    def test_five_or_more_repeats_are_not_collapsed(self):
        spoken = "map room " * 5
        self.assertEqual(normalize_utterance(spoken.strip()), spoken.strip().casefold())

    def test_single_word_repeats_collapse(self):
        self.assertEqual(normalize_utterance("map map map"), "map")


class ShelfFindingCase(ScenarioCase):
    def prepare_two_map_labels(self, priority_a=5, priority_b=5):
        self.call('install-label', {
            'label': 'lab-a2', 'node': 'bay-a', 'title': 'Map Room',
            'aisle': 'A-2', 'width': 120,
        }, role='operator')
        self.call('install-label', {
            'label': 'lab-b1', 'node': 'bay-a', 'title': 'Floor Plan Rack',
            'aisle': 'B-1', 'width': 120,
        }, role='operator')
        self.call('record-fragment', {
            'fragment': 'frag-maproom', 'label': 'lab-a2', 'term': 'map room',
            'language': 'en', 'priority': priority_a,
        }, role='operator')
        self.call('record-fragment', {
            'fragment': 'frag-roommap', 'label': 'lab-b1', 'term': 'room map',
            'language': 'en', 'priority': priority_b,
        }, role='operator')
        for fragment in ('frag-maproom', 'frag-roommap'):
            self.call('approve-term', {'fragment': fragment, 'revision': 1}, role='admin')
        for fragment, target, probe, term in (
            ('frag-maproom', 'lab-a2', 'P-map-1', 'map room'),
            ('frag-maproom', 'lab-a2', 'P-map-2', 'map room map room'),
            ('frag-roommap', 'lab-b1', 'P-room-1', 'room map'),
            ('frag-roommap', 'lab-b1', 'P-room-2', 'room map room map'),
        ):
            self.call('shadow-search', {
                'probe': probe, 'node': 'bay-a', 'query_term': term,
                'language': 'en', 'target': target, 'variant': fragment,
            }, role='operator')
        for fragment, label_version in (('frag-maproom', 1), ('frag-roommap', 1)):
            gate = self.call('live-shadow-gate', {'node': 'bay-a', 'fragment': fragment}, role='operator')
            self.assertTrue(gate['passed'])
            self.call('publish-term', {
                'release': f'rel-{fragment}', 'node': 'bay-a', 'fragment': fragment,
                'epoch': gate['epoch'], 'label_version': label_version,
                'fragment_version': gate['fragment_version'],
            }, role='admin')
        self.call('heartbeat-node', {'node': 'bay-a', 'heartbeat': 200}, role='operator')

    def fill_approved_vocabulary(self, total=256):
        existing = self.call('approved-ranking', {'language': 'en'}, role='viewer')['count']
        fillers = total - existing
        words = ('atlas', 'chart', 'index', 'guide', 'desk', 'hall', 'west', 'east', 'north', 'south')
        for index in range(fillers):
            self.call('record-fragment', {
                'fragment': f'frag-fill-{index:03d}', 'label': 'lab2',
                'term': f'{words[index % len(words)]} {index}',
                'language': 'en', 'priority': 1,
            }, role='operator')
            self.call('approve-term', {'fragment': f'frag-fill-{index:03d}', 'revision': 1}, role='admin')


class PhraseRoutingTests(ShelfFindingCase):
    def setUp(self):
        super().setUp()
        self.prepare_two_map_labels()

    def test_each_phrase_lights_its_own_shelf(self):
        room = self.call('terminal-search', {'node': 'bay-a', 'term': 'map room', 'language': 'en', 'at': 205}, role='viewer')
        rack = self.call('terminal-search', {'node': 'bay-a', 'term': 'room map', 'language': 'en', 'at': 205}, role='viewer')
        self.assertEqual(room['matches'][0]['label'], 'lab-a2')
        self.assertEqual(room['matches'][0]['aisle'], 'A-2')
        self.assertEqual(rack['matches'][0]['label'], 'lab-b1')
        self.assertEqual(rack['matches'][0]['aisle'], 'B-1')

    def test_repeated_utterance_points_at_the_same_shelf_as_saying_it_once(self):
        for phrase in ('map room', 'room map'):
            once = self.call('terminal-search', {'node': 'bay-a', 'term': phrase, 'language': 'en', 'at': 205}, role='viewer')
            for repeats in range(2, 5):
                with self.subTest(phrase=phrase, repeats=repeats):
                    heard = ' '.join([phrase] * repeats)
                    repeated = self.call('terminal-search', {'node': 'bay-a', 'term': heard, 'language': 'en', 'at': 205}, role='viewer')
                    self.assertEqual(repeated['mode'], 'keyword')
                    self.assertEqual(len(repeated['matches']), 1)
                    self.assertEqual(repeated['matches'][0]['label'], once['matches'][0]['label'])
                    self.assertEqual(repeated['matches'][0]['aisle'], once['matches'][0]['aisle'])

    def test_single_map_lights_exactly_one_deterministic_panel(self):
        first = self.call('terminal-search', {'node': 'bay-a', 'term': 'map', 'language': 'en', 'at': 205}, role='viewer')
        second = self.call('terminal-search', {'node': 'bay-a', 'term': 'map', 'language': 'en', 'at': 205}, role='viewer')
        self.assertEqual(first['mode'], 'keyword')
        self.assertEqual(len(first['matches']), 1)
        self.assertEqual(first['matches'][0]['label'], second['matches'][0]['label'])
        self.assertIn(first['matches'][0]['label'], ('lab-a2', 'lab-b1'))

    def test_ranking_is_identical_for_normalized_and_raw_repeats(self):
        with transaction(self.db) as conn:
            once = rank(conn, 'bay-a', 'map room', 'en')
            repeated = rank(conn, 'bay-a', 'map room map room map room', 'en')
        self.assertEqual([row['fragment'] for row in once], [row['fragment'] for row in repeated])
        self.assertEqual(once[0]['label'], 'lab-a2')


class TicketTests(ShelfFindingCase):
    def setUp(self):
        super().setUp()
        self.prepare_two_map_labels()

    def test_keyword_search_issues_a_ticket_number_for_the_lit_panel(self):
        result = self.call('terminal-search', {'node': 'bay-a', 'term': 'map room', 'language': 'en', 'at': 205}, role='viewer', key='reader-1')
        self.assertIn('ticket', result)
        ticket_no = result['ticket']['ticket_no']
        self.assertTrue(ticket_no.startswith('TK-'))
        record = self.call('ticket-record', {'ticket_no': ticket_no}, role='viewer')
        self.assertEqual(record['issued']['label'], 'lab-a2')
        self.assertEqual(record['issued']['aisle'], 'A-2')
        self.assertEqual(record['node'], 'bay-a')
        self.assertFalse(record['current']['withdrawn'])

    def test_lost_reply_retry_does_not_reissue_a_number(self):
        first = self.call('terminal-search', {'node': 'bay-a', 'term': 'map room', 'language': 'en', 'at': 205}, role='viewer', key='reader-2')
        retry = self.call('terminal-search', {'node': 'bay-a', 'term': 'map room', 'language': 'en', 'at': 205}, role='viewer', key='reader-2')
        self.assertEqual(retry['ticket']['ticket_no'], first['ticket']['ticket_no'])
        with transaction(self.db) as conn:
            count = conn.execute("SELECT count(*) FROM tickets WHERE request_key='reader-2'").fetchone()[0]
            replies = conn.execute("SELECT count(*) FROM service_replies WHERE request_key='reader-2'").fetchone()[0]
        self.assertEqual(count, 1)
        self.assertEqual(replies, 1)

    def test_same_key_with_different_body_is_rejected(self):
        self.call('terminal-search', {'node': 'bay-a', 'term': 'map room', 'language': 'en', 'at': 205}, role='viewer', key='reader-3')
        self.rejected(409, 'terminal-search', {'node': 'bay-a', 'term': 'room map', 'language': 'en', 'at': 205}, role='viewer', key='reader-3')

    def test_searches_without_key_each_get_their_own_number(self):
        first = self.call('terminal-search', {'node': 'bay-a', 'term': 'map', 'language': 'en', 'at': 205}, role='viewer')
        second = self.call('terminal-search', {'node': 'bay-a', 'term': 'map', 'language': 'en', 'at': 205}, role='viewer')
        self.assertNotEqual(first['ticket']['ticket_no'], second['ticket']['ticket_no'])

    def test_ticket_keeps_original_destination_after_that_label_is_withdrawn(self):
        result = self.call('terminal-search', {'node': 'bay-a', 'term': 'map room', 'language': 'en', 'at': 205}, role='viewer', key='reader-4')
        ticket_no = result['ticket']['ticket_no']
        self.call('archive-label', {'label': 'lab-a2', 'revision': 1}, role='admin')
        record = self.call('ticket-record', {'ticket_no': ticket_no}, role='viewer')
        self.assertEqual(record['issued']['label'], 'lab-a2')
        self.assertEqual(record['issued']['aisle'], 'A-2')
        self.assertEqual(record['current']['state'], 'archived')
        self.assertTrue(record['current']['withdrawn'])

    def test_the_other_open_shelf_is_not_rewritten_into_the_old_ticket(self):
        result = self.call('terminal-search', {'node': 'bay-a', 'term': 'map room', 'language': 'en', 'at': 205}, role='viewer', key='reader-5')
        self.call('archive-label', {'label': 'lab-a2', 'revision': 1}, role='admin')
        record = self.call('ticket-record', {'ticket_no': result['ticket']['ticket_no']}, role='viewer')
        self.assertNotEqual(record['issued']['label'], 'lab-b1')
        followup = self.call('terminal-search', {'node': 'bay-a', 'term': 'room map', 'language': 'en', 'at': 205}, role='viewer')
        self.assertEqual(followup['matches'][0]['label'], 'lab-b1')

    def test_unknown_ticket_number_is_rejected(self):
        self.rejected(404, 'ticket-record', {'ticket_no': 'TK-999999'}, role='viewer', code='missing_record')


class MemoryBudgetTests(ShelfFindingCase):
    def test_map_query_stays_under_64kib_with_full_vocabulary(self):
        self.prepare_two_map_labels()
        self.fill_approved_vocabulary(256)
        with transaction(self.db) as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM fragments WHERE state='approved' AND language='en'").fetchone()[0],
                256,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM fragments WHERE state='approved' AND term LIKE '%map%'").fetchone()[0],
                2,
            )
            tracemalloc.start()
            try:
                found = rank(conn, 'bay-a', 'map', 'en')
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertEqual({row['fragment'] for row in found}, {'frag-maproom', 'frag-roommap'})
        self.assertLessEqual(peak, 64 * 1024)
