"""Scenario tests of requests and exchanges for more than two, from booking through to leaving"""
import unittest
from unittest.mock import Mock, patch
import datetime
import anvil.tables as tables
import anvil.tables.query as q
from anvil.tables import app_tables
from .misc_server_test import ADMIN, USER2, USER3
from . import request_slow_test as rst
from empathy_chat import request_interactor as ri
from empathy_chat import request_gateway as rg
from empathy_chat import requests as rs
from empathy_chat import exchange_gateway as eg
from empathy_chat import exchange_interactor as ei
from empathy_chat import matching
from empathy_chat import notifies as n
from empathy_chat import parameters as p
from empathy_chat import portable as port
from empathy_chat import server_misc as sm
from empathy_chat.exceptions import InvalidRequestError
from empathy_chat.relationship import Relationship

TRIAD, PAIR_OR_TRIAD, PAIR = (3, 3), (2, 3), (2, 2)


class ScenarioTest(unittest.TestCase):
  """Provides brief ways to act as each user and to check what they'd see, cleaning up whatever is created"""
  def setUp(self):
    self.start_dt = sm.now()
    self.added_users = []
    self.notices = [] # (user, title) of each essential notification
    self.pings = Mock()
    for target, name, mock in [
      (n, 'email_send', Mock()), (n, 'send_sms', Mock()),
      (n, 'notify_essential_bg', lambda user, title, content, from_name="": self.notices.append((user, title))),
      (n, 'notify_match_cancel_bg', lambda user, start, canceler_name="": self.notices.append((user, "cancelled"))),
      (ri.RequestManager, 'notify_edit', Mock()),
      (ei, 'ping', self.pings),
      (ei, '_notify_late_for_chat', Mock()),
    ]:
      patcher = patch.object(target, name, mock)
      patcher.start()
      self.addCleanup(patcher.stop)
    for user in (ADMIN, USER2, USER3):
      user['status'] = None

  def tearDown(self):
    since_start = q.greater_than_or_equal_to(self.start_dt)
    request_rows = list(app_tables.requests.search(create_dt=since_start))
    participant_rows = list(app_tables.participants.search(request=q.any_of(*request_rows))) if request_rows else []
    exchange_rows = {row for p_row in participant_rows for row in app_tables.exchanges.search(participants=[p_row])}
    with tables.batch_delete:
      for row in [*exchange_rows, *(a for p_row in participant_rows for a in p_row['appearances']), *participant_rows, *request_rows, *self.added_users]:
        row.delete()

  def add_users(self, *first_names):
    """Add users who, like all the others from then on, are closely connected to everyone"""
    everyone_close = lambda other_users, user: {u: Relationship(distance=1, min_trust_level=3) for u in other_users}
    patcher = patch.object(matching, 'relationships', everyone_close)
    patcher.start()
    self.addCleanup(patcher.stop)
    new_users = [
      app_tables.users.add_row(email=f"{name}@example.com", first_name=name, trust_level=3)
      for name in first_names
    ]
    self.added_users.extend(new_users)
    return new_users

  def request(self, user, sizes, start_now=False, hours=(1,), **kwargs):
    times = [port.ProposalTime(start_now=True)] if start_now else [
      port.ProposalTime(start_date=self.start_dt + datetime.timedelta(hours=n), **kwargs) for n in hours
    ]
    rst.add_request(user, port.Proposal(
      user=user.get_id(), min_size=sizes[0], max_size=sizes[1], times=times,
      eligible_all=True, eligible=0, eligible_users=[], eligible_groups=[], eligible_starred=False,
    ))

  def rows(self, user):
    return ri.get_visible_requests_as_port_view_items(user)

  def accept(self, user, hours=None, only_with=None):
    """Accept the only request the user can see that they haven't already (`hours`: only looking at those starting this much later)"""
    [row] = [
      row for row in self.rows(user)
      if not row['prop'].own and user.get_id() not in row['prop_time'].users_accepting
      and (hours is None or row['prop_time'].start_date == self.start_dt + datetime.timedelta(hours=hours))
    ]
    eligibility = dict(eligible_users=[u.get_id() for u in only_with]) if only_with else dict(eligible_all=True)
    ri.accept_request(user, row['prop_time'].time_id, row['prop_time'].users_accepting, eligibility)

  def cancel(self, user):
    [row] = [row for row in self.rows(user) if row['prop'].own or user.get_id() in row['prop_time'].users_accepting]
    ri.cancel_request(user, row['prop_time'].time_id)

  def exchange(self, user):
    [exchange] = eg.exchanges_by_user(user)
    return exchange

  def leave_upcoming(self, user):
    ei.leave_exchange(user, self.exchange(user).exchange_id)

  def join(self, user):
    ei._join_exchange_update(user, self.exchange(user).exchange_id)

  def assert_seen(self, user, *expected):
    """`expected`: (host, users_accepting) for each request the user should see"""
    seen = [(row['prop'].user, set(row['prop_time'].users_accepting)) for row in self.rows(user)]
    self.assertCountEqual(seen, [(host.get_id(), {u.get_id() for u in accepting}) for host, accepting in expected])

  def assert_scheduled(self, *users):
    for user in users:
      [match_dict] = ei.upcoming_match_dicts(user)
      self.assertCountEqual(match_dict['other_user_ids'], [u.get_id() for u in users if u != user])

  def assert_not_scheduled(self, *users):
    for user in users:
      self.assertEqual(ei.upcoming_match_dicts(user), [])

  def assert_statuses(self, *statuses):
    for user in (ADMIN, USER2, USER3):
      user.update()
    self.assertEqual((ADMIN['status'], USER2['status'], USER3['status']), statuses)


class SchedulingTest(ScenarioTest):
  def test_triad_is_scheduled_once_two_have_accepted(self):
    self.request(ADMIN, TRIAD)
    self.accept(USER2)
    self.assert_not_scheduled(ADMIN, USER2)
    self.assertEqual(self.notices, [])
    for user in (ADMIN, USER2, USER3):
      self.assert_seen(user, (ADMIN, [USER2]))
    self.accept(USER3)
    self.assert_scheduled(ADMIN, USER2, USER3)
    for user in (ADMIN, USER2, USER3):
      self.assert_seen(user)

  def test_only_others_hear_of_an_acceptance(self):
    [fourth] = self.add_users("Fourth")
    self.request(ADMIN, TRIAD)
    self.accept(USER2, only_with=[ADMIN, fourth])
    [acceptance] = rg.requests_by_user(USER2)
    with patch.object(n, 'notify_requests') as notify_requests, patch.object(ri, 'all_eligible_users', return_value={ADMIN, fourth}):
      ri.notify_edit_bg(USER2, rs.Requests([acceptance]), rs.Requests([]))
    [call] = notify_requests.call_args_list
    self.assertEqual(call.args[:2], (fourth, USER2))

  def test_third_joins_scheduled_pair(self):
    self.request(ADMIN, PAIR_OR_TRIAD)
    self.accept(USER2)
    self.assert_scheduled(ADMIN, USER2)
    pair_exchange = self.exchange(ADMIN)
    self.assert_seen(ADMIN)
    self.assert_seen(USER2)
    self.assert_seen(USER3, (ADMIN, [USER2]))
    self.accept(USER3)
    self.assert_scheduled(ADMIN, USER2, USER3)
    self.assertEqual(self.exchange(USER3).room_code, pair_exchange.room_code)
    self.assertEqual(self.exchange(USER3).exchange_id, pair_exchange.exchange_id)
    self.assertTrue(self.pings.call_args.kwargs['is_addition'])
    self.assertEqual(list(rg.current_requests()), [])

  def test_cannot_accept_once_taken(self):
    self.request(ADMIN, PAIR)
    [row] = self.rows(USER3)
    self.accept(USER2)
    with self.assertRaises(InvalidRequestError):
      ri.accept_request(USER3, row['prop_time'].time_id)
    self.assert_not_scheduled(USER3)
    self.assertEqual(list(rg.requests_by_user(USER3)), [])

  def test_accepting_a_triad_that_someone_else_just_accepted(self):
    self.request(ADMIN, TRIAD)
    [row] = self.rows(USER3)
    self.accept(USER2)
    ri.accept_request(USER3, row['prop_time'].time_id, [], dict(eligible_all=True))
    self.assert_scheduled(ADMIN, USER2, USER3)

  def test_withdraw_acceptance(self):
    self.request(ADMIN, TRIAD)
    self.accept(USER2)
    self.cancel(USER2)
    for user in (ADMIN, USER2, USER3):
      self.assert_seen(user, (ADMIN, []))

  def test_host_cancels_accepted_request(self):
    self.request(ADMIN, TRIAD)
    self.accept(USER2)
    self.cancel(ADMIN)
    self.assertEqual(self.notices, [])
    for user in (ADMIN, USER2, USER3):
      self.assert_seen(user, (USER2, []))

  def test_cancelling_a_request_notifies_nobody(self):
    self.request(ADMIN, TRIAD)
    with patch.object(ri, 'all_eligible_users', return_value={USER2, USER3}):
      self.cancel(ADMIN)
    self.assert_seen(USER2)
    n.email_send.assert_not_called()
    n.send_sms.assert_not_called()
    self.assertEqual(self.notices, [])

  def test_first_to_accept_cannot_keep_others_out(self):
    fourth, fifth = self.add_users("Fourth", "Fifth")
    self.request(ADMIN, TRIAD)
    self.accept(USER2, only_with=[fifth])
    self.assert_seen(USER3, (ADMIN, []))
    self.assert_seen(fifth, (ADMIN, [USER2]))
    self.accept(USER3)
    self.accept(fourth)
    self.assert_scheduled(ADMIN, USER3, fourth)
    self.assertEqual(self.notices, [])
    self.assert_seen(USER2, (USER2, []))
    self.assert_seen(fifth, (USER2, []))

  def test_acceptance_outlasts_the_request_it_accepted(self):
    c, d, e, f = USER3, *self.add_users("D", "E", "F")
    self.request(ADMIN, TRIAD, hours=(1, 3))
    self.accept(USER2, hours=1)
    self.accept(c, hours=3)
    self.accept(d, hours=3)
    self.assert_scheduled(ADMIN, c, d)
    self.assert_seen(ADMIN, (USER2, []))
    self.accept(e, hours=1)
    self.accept(f, hours=1)
    self.assert_scheduled(USER2, e, f)
    self.assert_scheduled(ADMIN, c, d)
    self.assertEqual(list(rg.current_requests()), [])

  def test_other_accepted_times_are_dropped_once_scheduled_together(self):
    self.request(ADMIN, TRIAD, hours=(1, 3))
    self.accept(USER2, hours=1)
    self.accept(USER2, hours=3)
    self.accept(USER3, hours=3)
    self.assert_scheduled(ADMIN, USER2, USER3)
    self.assertEqual(list(rg.current_requests()), [])

  def test_cannot_cancel_request_of_another(self):
    self.request(ADMIN, TRIAD)
    ri.cancel_request(USER2, self.rows(ADMIN)[0]['prop_time'].time_id)
    self.assert_seen(ADMIN, (ADMIN, []))

  def test_host_changes_time_of_accepted_request(self):
    self.request(ADMIN, TRIAD)
    self.accept(USER2)
    [row] = self.rows(ADMIN)
    row['prop_time'].start_date += datetime.timedelta(hours=2)
    row['prop_time'].expire_date += datetime.timedelta(hours=2)
    rst.edit_request(ADMIN, row['prop'])
    self.assert_seen(USER2, (ADMIN, []), (USER2, []))
    self.assertEqual(self.notices, [])


class LeavingUpcomingTest(ScenarioTest):
  def schedule(self, sizes, **kwargs):
    self.request(ADMIN, sizes, **kwargs)
    self.accept(USER2)
    self.accept(USER3)
    self.assert_scheduled(ADMIN, USER2, USER3)
    self.notices.clear()

  def test_triad_acceptor_leaves(self):
    self.schedule(TRIAD)
    self.leave_upcoming(USER3)
    self.assert_not_scheduled(ADMIN, USER2, USER3)
    self.assertCountEqual(self.notices, [(ADMIN, "change to your upcoming chat"), (USER2, "change to your upcoming chat")])
    for user in (ADMIN, USER2, USER3):
      self.assert_seen(user, (ADMIN, [USER2]))
    self.accept(USER3)
    self.assert_scheduled(ADMIN, USER2, USER3)

  def test_triad_host_leaves(self):
    self.schedule(TRIAD)
    self.leave_upcoming(ADMIN)
    self.assert_not_scheduled(ADMIN, USER2, USER3)
    self.assert_seen(ADMIN, (USER2, [USER3]))
    self.leave_waiting_pair()

  def leave_waiting_pair(self):
    self.cancel(USER2)
    self.assert_seen(USER2, (USER3, []))
    self.cancel(USER3)
    self.assertEqual(list(rg.current_requests()), [])

  def test_pair_or_triad_continues_as_a_pair(self):
    self.schedule(PAIR_OR_TRIAD)
    self.leave_upcoming(ADMIN)
    self.assert_not_scheduled(ADMIN)
    self.assert_scheduled(USER2, USER3)
    self.assert_seen(ADMIN, (USER2, [USER3]))
    self.accept(ADMIN)
    self.assert_scheduled(ADMIN, USER2, USER3)

  def test_pair_is_cancelled(self):
    self.request(ADMIN, PAIR_OR_TRIAD)
    self.accept(USER2)
    self.leave_upcoming(USER2)
    self.assert_not_scheduled(ADMIN, USER2)
    self.assertIn((ADMIN, "cancelled"), self.notices)
    self.assertEqual(list(rg.current_requests()), [])

  def test_too_late_to_find_someone_else(self):
    self.schedule(TRIAD)
    for row in app_tables.requests.search(create_dt=q.greater_than_or_equal_to(self.start_dt)):
      row['expire_dt'] = sm.now() - datetime.timedelta(minutes=1)
    self.leave_upcoming(USER3)
    self.assert_not_scheduled(ADMIN, USER2, USER3)
    self.assertCountEqual(self.notices, [(ADMIN, "cancelled"), (USER2, "cancelled")])

  def test_replaced_by_someone_already_waiting(self):
    [fourth] = self.add_users("Fourth")
    self.schedule(TRIAD)
    self.request(fourth, TRIAD)
    self.assert_not_scheduled(fourth)
    self.leave_upcoming(USER2)
    self.assert_scheduled(ADMIN, USER3, fourth)
    self.assertEqual(self.notices, [])
    self.leave_upcoming(USER3)


class InTheRoomTest(ScenarioTest):
  def schedule(self, sizes):
    self.request(ADMIN, sizes)
    self.accept(USER2)
    self.accept(USER3)
    self.notices.clear()
    self.exchange_soon()

  def exchange_soon(self):
    [record] = eg.exchanges_by_user(ADMIN, records=True)
    record._row['start_dt'] = sm.now()

  def test_triad_gathers_before_starting(self):
    self.schedule(TRIAD)
    self.join(ADMIN)
    self.join(USER2)
    self.assert_statuses("waiting", "waiting", None)
    room_code = self.exchange(ADMIN).room_code
    self.assertNotEqual(ei.init_match_form(USER2.get_id())['jitsi_code'], room_code)
    update = ei.update_match_form(USER2.get_id())
    self.assertNotIn('jitsi_code', update)
    self.assertIn(USER3['first_name'], update['waiting_note'])
    self.join(USER3)
    self.assert_statuses("matched", "matched", "matched")
    self.assertEqual(ei.update_match_form(USER2.get_id())['jitsi_code'], room_code)

  def test_triad_ends_when_one_leaves(self):
    self.schedule(TRIAD)
    for user in (ADMIN, USER2, USER3):
      self.join(user)
    ei.leave_current_exchange(USER2)
    self.assert_statuses(None, None, None)
    self.assert_not_scheduled(ADMIN, USER2, USER3)

  def test_pair_or_triad_ends_when_only_one_is_left(self):
    self.schedule(PAIR_OR_TRIAD)
    for user in (ADMIN, USER2, USER3):
      self.join(user)
    ei.leave_current_exchange(ADMIN)
    self.assert_statuses(None, "matched", "matched")
    self.assertTrue(self.exchange(USER2).participant_by_id(ADMIN.get_id())['complete_dt'])
    ei.leave_current_exchange(USER2)
    self.assert_statuses(None, None, None)
    self.assert_not_scheduled(ADMIN, USER2, USER3)

  def test_absent_person_cancels_without_ending_the_chat(self):
    self.schedule(PAIR_OR_TRIAD)
    self.join(ADMIN)
    self.join(USER2)
    self.leave_upcoming(USER3)
    self.assert_statuses("matched", "matched", None)
    self.assert_scheduled(ADMIN, USER2)

  def test_third_can_join_scheduled_pair_after_someone_enters(self):
    self.request(ADMIN, PAIR_OR_TRIAD)
    self.accept(USER2)
    self.exchange_soon()
    self.join(ADMIN)
    self.join(USER2)
    self.assert_statuses("matched", "matched", None)
    self.assertEqual(len(ei.update_match_form(ADMIN.get_id())['them']), 1)
    self.accept(USER3)
    self.assert_scheduled(ADMIN, USER2, USER3)
    self.assert_statuses("matched", "matched", None)
    self.join(USER3)
    self.assert_statuses("matched", "matched", "matched")
    self.assertEqual(len(ei.update_match_form(ADMIN.get_id())['them']), 2)

  def test_scheduled_pair_is_closed_to_others_after_its_deadline(self):
    self.request(ADMIN, PAIR_OR_TRIAD)
    self.accept(USER2)
    for row in app_tables.requests.search(create_dt=q.greater_than_or_equal_to(self.start_dt)):
      row['expire_dt'] = sm.now() - datetime.timedelta(minutes=1)
    self.assert_seen(USER3)
    self.assert_scheduled(ADMIN, USER2)

  def test_leaving_while_gathering(self):
    self.schedule(TRIAD)
    self.join(ADMIN)
    self.join(USER2)
    ei.leave_current_exchange(ADMIN)
    self.assert_statuses(None, None, None)
    self.assert_seen(ADMIN, (USER2, [USER3]))


class NowTriadTest(ScenarioTest):
  def setUp(self):
    super().setUp()
    patcher = patch.object(p, 'BUFFER_SECONDS', -1) # so that they have to confirm
    patcher.start()
    self.addCleanup(patcher.stop)
    self.request(ADMIN, TRIAD, start_now=True)
    self.accept(USER2)
    self.assert_statuses("requesting", "requesting", None)
    self.assertIn("1 more person", ei.update_match_form(ADMIN.get_id())['waiting_note'])
    self.accept(USER3)
    self.assert_statuses("pinged", "pinged", "pinging")

  def test_everyone_must_confirm(self):
    ei.confirm_ready_in_transaction(ADMIN)
    self.assert_statuses("waiting", "pinged", "pinging")
    ei.confirm_ready_in_transaction(USER2)
    self.assert_statuses("matched", "matched", "matched")

  def test_one_declines(self):
    ei.confirm_ready_in_transaction(ADMIN)
    ei.leave_current_exchange(USER2)
    self.assert_statuses("requesting", None, "requesting")
    self.accept(USER2)
    self.assert_statuses("pinged", "pinging", "pinged")

  def test_host_disappears(self):
    ei.leave_current_exchange(USER3)
    self.assert_statuses("requesting", "requesting", None)
    host_row = app_tables.requests.get(user=ADMIN, current=True)
    host_row['start_dt'] = sm.now() - datetime.timedelta(minutes=2)
    host_row['expire_dt'] = sm.now() - datetime.timedelta(minutes=1)
    self.assert_seen(USER3, (USER2, []))
    self.assert_statuses(None, "requesting", None)
