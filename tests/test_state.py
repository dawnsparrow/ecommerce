import pytest

from app.tasks.state import Action, Status, TaskView, TransitionError, allowed_actor, transition


def view(status, **kw):
    base = dict(has_reviewer=True, requires_owner_approval=True, rounds_used=0, max_rounds=3)
    return TaskView(status=status, **{**base, **kw})


def test_happy_path_with_owner_approval():
    assert transition(view(Status.PENDING), Action.START).status == Status.IN_PROGRESS
    assert transition(view(Status.IN_PROGRESS), Action.SUBMIT).status == Status.IN_REVIEW
    assert transition(view(Status.IN_REVIEW), Action.REVIEW_PASS).status == Status.AWAITING_APPROVAL
    assert transition(view(Status.AWAITING_APPROVAL), Action.OWNER_APPROVE).status == Status.DONE


def test_pass_goes_straight_to_done_without_owner_approval():
    assert transition(view(Status.IN_REVIEW, requires_owner_approval=False), Action.REVIEW_PASS).status == Status.DONE


def test_submit_without_reviewer_skips_review():
    assert transition(view(Status.IN_PROGRESS, has_reviewer=False), Action.SUBMIT).status == Status.AWAITING_APPROVAL
    out = transition(view(Status.IN_PROGRESS, has_reviewer=False, requires_owner_approval=False), Action.SUBMIT)
    assert out.status == Status.DONE


def test_reject_sends_back_and_counts_round():
    out = transition(view(Status.IN_REVIEW, rounds_used=1), Action.REVIEW_REJECT)
    assert (out.status, out.rounds_used) == (Status.IN_PROGRESS, 2)


def test_reject_escalates_when_rounds_exhausted():
    out = transition(view(Status.IN_REVIEW, rounds_used=2), Action.REVIEW_REJECT)
    assert (out.status, out.rounds_used) == (Status.ESCALATED, 3)


def test_owner_reject_resets_rounds():
    for status in (Status.AWAITING_APPROVAL, Status.ESCALATED):
        out = transition(view(status, rounds_used=3), Action.OWNER_REJECT)
        assert (out.status, out.rounds_used) == (Status.IN_PROGRESS, 0)


def test_owner_can_approve_escalated():
    assert transition(view(Status.ESCALATED, rounds_used=3), Action.OWNER_APPROVE).status == Status.DONE


def test_fail_and_retry_returns_to_where_it_failed():
    failed = transition(view(Status.IN_REVIEW), Action.FAIL)
    assert (failed.status, failed.failed_from) == (Status.FAILED, Status.IN_REVIEW)
    assert transition(view(Status.FAILED, failed_from=Status.IN_REVIEW), Action.RETRY).status == Status.IN_REVIEW


@pytest.mark.parametrize(
    "status,action",
    [
        (Status.PENDING, Action.SUBMIT),
        (Status.IN_PROGRESS, Action.REVIEW_PASS),
        (Status.IN_REVIEW, Action.OWNER_APPROVE),
        (Status.DONE, Action.CANCEL),
        (Status.DONE, Action.START),
        (Status.CANCELLED, Action.RETRY),
    ],
)
def test_invalid_transitions_raise(status, action):
    with pytest.raises(TransitionError):
        transition(view(status), action)


def test_actor_permissions():
    assert allowed_actor(Action.SUBMIT, "copywriter", "copywriter", "listing_reviewer")
    assert not allowed_actor(Action.SUBMIT, "listing_reviewer", "copywriter", "listing_reviewer")
    assert not allowed_actor(Action.REVIEW_PASS, "copywriter", "copywriter", "listing_reviewer")
    assert not allowed_actor(Action.OWNER_APPROVE, "listing_reviewer", "copywriter", "listing_reviewer")
    assert allowed_actor(Action.OWNER_APPROVE, "owner", "copywriter", "listing_reviewer")
