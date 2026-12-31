"""Fast tests of who may be matched with whom (no data tables needed)"""
import unittest
from unittest.mock import patch
from datetime import timedelta
from empathy_chat import matching
from empathy_chat import request_gateway
from empathy_chat import helper as h
from empathy_chat.relationship import Relationship
from empathy_chat.requests import Request, ExchangeFormat, ExchangeProspect

NOW = h.now()


def request(user, sizes=(3, 3), hours=1, **kwargs):
  start_dt = NOW + timedelta(hours=hours)
  return Request(
    request_id=f"{user}{hours}", or_group_id=user, user=user, start_dt=start_dt, expire_dt=start_dt - timedelta(minutes=15),
    exchange_format=ExchangeFormat(25, ""), create_dt=NOW, min_size=sizes[0], max_size=sizes[1], pref_order=0, current=True, **kwargs,
  )


def users_of(eps):
  return sorted("".join(sorted(ep.users)) for ep in eps)


class GroupingTest(unittest.TestCase):
  def test_open_groups_are_all_combinations(self):
    self.assertEqual(users_of(matching.open_groups([request("a"), request("b"), request("c")])),
                     ["a", "ab", "abc", "ac", "b", "bc", "c"])

  def test_different_times_are_not_combined(self):
    self.assertEqual(users_of(matching.open_groups([request("a"), request("b", hours=3)])), ["a", "b"])

  def test_pair_and_triad_requests_are_not_combined(self):
    self.assertEqual(users_of(matching.open_groups([request("a"), request("b", (2, 2))])), ["a", "b"])

  def test_acceptance_does_not_tie_up_what_it_accepted(self):
    requests = [request("a"), request("b", with_users=["a"])]
    self.assertEqual(users_of(matching.open_groups(requests)), ["a", "ab", "b"])
    self.assertEqual(users_of(matching.potential_matches([request("c")], requests)), ["abc", "ac", "bc"])

  def test_acceptance_is_kept_with_what_it_accepted_if_possible(self):
    a, b, c, d = request("a"), request("b", with_users=["a"]), request("c"), request("d")
    eps = [ExchangeProspect(rs) for rs in ([b, c, d], [a, b, d])]
    self.assertEqual(matching.selected_exchange(eps), eps[1])

  def test_scheduled_exchange_is_joined_as_a_whole(self):
    requests = [request("a", (2, 3)), request("b", (2, 3))]
    booked = [[r.request_id for r in requests]]
    self.assertEqual(users_of(matching.potential_matches([request("c", (2, 3))], requests, booked)), ["abc"])
    self.assertEqual(users_of(matching.potential_matches([request("c", (2, 2))], requests, booked)), [])

  def test_scheduled_exchange_is_closed_once_any_request_has_expired(self):
    requests = [request("a", (2, 3)), request("b", (2, 3))]
    booked = [[r.request_id for r in requests]]
    self.assertEqual(matching.potential_matches([request("c", (2, 3))], requests[:1], booked), [])

  def test_selected_exchange(self):
    a, b, c, later = request("a", (2, 3)), request("b", (2, 3)), request("c", (2, 3)), request("a", (2, 3), hours=5)
    eps = [ExchangeProspect(rs) for rs in ([a, b], [a, b, c], [later, request("b", (2, 3), hours=5)], [a])]
    self.assertEqual(matching.selected_exchange(eps), eps[1])
    self.assertIsNone(matching.selected_exchange([ExchangeProspect([request("a"), request("b")])]))


class FakeRow(dict):
  def __init__(self, user_id):
    super().__init__(trust_level=3)
    self.user_id = user_id
  
  def get_id(self):
    return self.user_id
  
  def __hash__(self):
    return hash(self.user_id)

  def __eq__(self, other):
    return self is other

  def __ne__(self, other):
    return self is not other


class FakeRecord:
  def __init__(self, request, user):
    self.entity, self.user = request, user
    self.eligibility_spec = dict(user=user, eligible_all=request.eligible_all, eligible_users=[], eligible_starred=False,
                                 eligible_groups=[], eligible=request.eligible)


class EligibilityTest(unittest.TestCase):
  """Here, a and b are only connected to each other through c"""
  def setUp(self):
    self.users = {u: FakeRow(u) for u in "abc"}
    def relationships(other_users, user):
      return {u: Relationship(distance=2 if "c" in (u.user_id, user.user_id) else 99, min_trust_level=3) for u in other_users}
    self.patcher = patch.object(matching, 'relationships', relationships)
    self.patcher.start()

  def tearDown(self):
    self.patcher.stop()

  def allowed_groups(self, *requests):
    eligibility = matching.Eligibility([FakeRecord(r, self.users[r.user]) for r in requests])
    return users_of(matching.open_groups(requests, is_allowed=eligibility.is_allowed))

  def test_third_person_can_link_the_other_two(self):
    requests = [request(u, eligible_all=True) for u in "abc"]
    self.assertEqual(self.allowed_groups(*requests), ["a", "abc", "ac", "b", "bc", "c"])

  def test_no_link_in_a_pair(self):
    requests = [request(u, (2, 2), eligible_all=True) for u in "abc"]
    self.assertEqual(self.allowed_groups(*requests), ["a", "ac", "b", "bc", "c"])

  def test_everyone_must_be_invited(self):
    requests = [request("a", eligible=2), request("b", eligible_all=True), request("c", eligible_all=True)]
    self.assertEqual(self.allowed_groups(*requests), ["a", "ac", "b", "bc", "c"])

  def test_those_left_must_still_be_linked(self):
    eligibility = matching.Eligibility([], users=self.users.values())
    self.assertTrue(eligibility.are_linked(["a", "c"], 3))
    self.assertFalse(eligibility.are_linked(["a", "b"], 3))
