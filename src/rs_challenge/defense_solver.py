"""Pure combinatorial core for on-site defense slot scheduling.

The scheduling problem has two batches of teams.  Every team has a set of
usable slots, slots used by one team are removed for every other team in the
same combination, and teaching activities can already occupy slots.

Two operations are needed:

* :func:`bipartite_match` — can one concrete set of teams each receive a
  distinct usable, currently free slot?  This is ordinary bipartite matching,
  implemented with Kuhn's augmenting-path algorithm.
* :func:`robust_first_assignment` — used when the first batch is finalized.
  The returned assignment must not only schedule the first batch; *every*
  possible second-batch list that may pair with it has to fit into the
  remaining slots afterwards.  The search is exhaustive (backtracking over
  first-batch assignments) with match-feasibility pruning at every node and
  memoized dead-ends, which is ample for the documented limits (at most 24
  slots and 8 teams per combination).

Nothing in this module touches a database or HTTP layer; inputs are plain
lists/sets, so the logic is independently unit testable.
"""

from __future__ import annotations

from typing import Mapping, Sequence


def bipartite_match(
    teams: Sequence[str],
    allowed: Mapping[str, Sequence[str] | set[str]],
    blocked: set[str],
) -> dict[str, str] | None:
    """Return a team -> slot perfect matching, or ``None`` when impossible.

    ``blocked`` names slots already consumed (teaching occupancies, earlier
    notifications, or slots taken by another team in the same combination).
    Teams are processed in their given order and slots in sorted order so the
    chosen matching is deterministic.
    """

    match_slot: dict[str, str] = {}

    def augment(team: str, seen: set[str]) -> bool:
        for slot in sorted(set(allowed.get(team, ())) - blocked):
            if slot in seen:
                continue
            seen.add(slot)
            owner = match_slot.get(slot)
            if owner is None or augment(owner, seen):
                match_slot[slot] = team
                return True
        return False

    for team in teams:
        if not augment(team, set()):
            return None
    return {team: slot for slot, team in match_slot.items()}


def robust_first_assignment(
    first_teams: Sequence[str],
    second_lists: Sequence[Sequence[str]],
    allowed: Mapping[str, Sequence[str] | set[str]],
    blocked: set[str],
) -> dict[str, str] | None:
    """Find a first-batch assignment that keeps every possible second list fit.

    The assignment maps each first-batch team to a distinct usable slot not in
    ``blocked``.  For it to be acceptable, every roster in ``second_lists``
    must admit a perfect matching over the remaining slots (the blocked set
    plus the slots handed to the first batch).  Returns one such assignment,
    or ``None`` if none exists.

    Search order is deterministic: teams with the fewest options first
    (minimum-remaining-values), slots sorted.  A node is pruned as soon as the
    still-unassigned first-batch teams cannot be matched at all, and each
    terminal failure is memoized on (remaining teams, used slots).
    """

    first_order = sorted(first_teams, key=lambda t: (len(set(allowed.get(t, ())) - blocked), t))
    # Distinct second-batch rosters are enough; repeated rosters add no work.
    distinct_seconds: list[tuple[str, ...]] = []
    seen_rosters: set[tuple[str, ...]] = set()
    for roster in second_lists:
        key = tuple(sorted(roster))
        if key not in seen_rosters:
            seen_rosters.add(key)
            distinct_seconds.append(tuple(sorted(roster)))

    # Cheap top-level rejection: any single team without a usable slot, or a
    # second roster that cannot fit even before the first batch is placed.
    for team in first_order:
        if not (set(allowed.get(team, ())) - blocked):
            return None
    for roster in distinct_seconds:
        if bipartite_match(roster, allowed, set(blocked)) is None:
            return None

    failed: set[tuple[tuple[str, ...], frozenset[str]]] = set()

    def search(index: int, used: dict[str, str]) -> dict[str, str] | None:
        remaining = tuple(first_order[index:])
        memo_key = (remaining, frozenset(used.values()))
        if memo_key in failed:
            return None

        if index == len(first_order):
            occupied = set(blocked) | set(used.values())
            for roster in distinct_seconds:
                if bipartite_match(roster, allowed, occupied) is None:
                    failed.add(memo_key)
                    return None
            return dict(used)

        team = first_order[index]

        # Prune: the unassigned first-batch teams must still be matchable
        # given the slots already taken.
        if bipartite_match(remaining, allowed, set(blocked) | set(used.values())) is None:
            failed.add(memo_key)
            return None

        for slot in sorted(set(allowed.get(team, ())) - blocked - set(used.values())):
            used[team] = slot
            result = search(index + 1, used)
            if result is not None:
                return result
            del used[team]

        failed.add(memo_key)
        return None

    return search(0, {})
