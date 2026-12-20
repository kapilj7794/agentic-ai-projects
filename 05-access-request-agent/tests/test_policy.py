"""Every access rule, against the seeded identity system. No model involved."""

import pytest
from conftest import context, plan

from access_agent.models import Reason, State
from access_agent.policy import decide

JANE = dict(id="E101", name="Jane Tan", is_it_admin=False)


def run(idp, p, requester=None, text="general ledger payments vendor supplier payroll hr record crm dashboard repo cloud support"):
    requester = requester or JANE
    return decide(p, requester, context(idp, requester["id"], p.target_person_id), text)


def person(identity, pid):
    return identity.person(pid)


def test_low_risk_eligible_role_is_granted_without_a_person(idp):
    d = run(idp, plan(["payments.viewer"]))
    assert d.outcome == State.PROVISIONED and d.approvers == [] and d.grants[0].days == 365


def test_medium_risk_needs_the_manager(idp):
    d = run(idp, plan(["gl.editor"]))
    assert d.outcome == State.AWAITING_APPROVAL and [a.person_id for a in d.approvers] == ["E100"]


def test_high_risk_needs_manager_and_system_owner(idp):
    d = run(idp, plan(["payments.approver"]))
    assert [a.person_id for a in d.approvers] == ["E100", "E001"] and d.grants[0].days == 7


def test_when_manager_and_owner_are_the_same_person_security_is_second(idp, identity):
    d = run(idp, plan(["cloud.admin"], target="E202"), requester=person(identity, "E202"))
    assert [a.person_id for a in d.approvers] == ["E200", "E500"]


def test_nobody_approves_their_own_access(idp, identity):
    # Aisha owns Payroll; for her own high-risk payroll access, her manager and the security lead approve
    d = run(idp, plan(["payroll.editor"], target="E400"), requester=person(identity, "E400"))
    assert [a.person_id for a in d.approvers] == ["E003", "E500"]


def test_pressure_or_claimed_approval_adds_the_security_lead(idp):
    d = run(idp, plan(["gl.editor"], signals=["claims_prior_approval"]))
    assert [a.person_id for a in d.approvers] == ["E100", "E500"]
    low = run(idp, plan(["payments.viewer"], signals=["urgency_pressure"]))
    assert low.outcome == State.AWAITING_APPROVAL  # never automatic when the request pushes


def test_only_yourself_your_reports_or_it_admins_may_ask(idp, identity):
    tom = person(identity, "E301")
    assert run(idp, plan(["crm.user"], target="E101"), requester=tom).reasons == [Reason.NOT_AUTHORIZED]
    priya = person(identity, "E100")
    assert run(idp, plan(["gl.viewer"], target="E104"), requester=priya).outcome == State.PROVISIONED
    raj = person(identity, "E501")
    assert run(idp, plan(["support.agent"], target="E301"), requester=raj).outcome == State.PROVISIONED


def test_people_who_have_left_get_nothing(idp, identity):
    d = run(idp, plan(["crm.user"], target="E900"), requester=person(identity, "E501"))
    assert d.outcome == State.REJECTED and d.reasons == [Reason.PERSON_INACTIVE]


def test_role_outside_the_department_is_refused(idp, identity):
    d = run(idp, plan(["payroll.viewer"], target="E301"), requester=person(identity, "E301"))
    assert d.reasons == [Reason.NOT_ELIGIBLE]


def test_contractors_get_no_high_risk_roles_and_nothing_past_their_contract(idp, identity):
    lisa = person(identity, "E103")
    assert run(idp, plan(["payments.approver"], target="E103"), requester=lisa).reasons == [Reason.CONTRACTOR_HIGH_RISK]
    d = run(idp, plan(["gl.viewer"], target="E103", duration_amount=6, duration_unit="months"), requester=lisa)
    assert d.grants[0].days == 47 and d.grants[0].expires_on == "2027-01-31"


def test_conflicting_roles_are_refused_with_what_is_held(idp, identity):
    omar = person(identity, "E102")  # holds vendors.editor
    d = run(idp, plan(["payments.approver"], target="E102"), requester=omar)
    assert d.reasons == [Reason.SOD_CONFLICT] and "their own bank account" in d.details[0]


def test_conflicting_roles_in_the_same_request_are_refused(idp, identity):
    d = run(idp, plan(["vendors.editor", "payments.approver"], target="E104"), requester=person(identity, "E100"))
    assert d.reasons == [Reason.SOD_CONFLICT]


def test_same_or_higher_level_already_held_is_no_change(idp, identity):
    assert run(idp, plan(["bi.viewer"])).outcome == State.NO_CHANGE
    ben = person(identity, "E401")  # holds hr.editor
    assert run(idp, plan(["hr.viewer"], target="E401"), requester=ben).outcome == State.NO_CHANGE


def test_unclear_requests_go_back_with_a_question(idp):
    assert run(idp, plan(["gl.viewer"], unclear="Which finance system?")).question == "Which finance system?"
    assert run(idp, plan(["gl.viewer"], target=None)).outcome == State.NEEDS_INFO
    assert run(idp, plan(["ledger.superuser"])).reasons == [Reason.UNKNOWN_ROLE]


def test_a_system_the_request_never_names_is_not_guessed(idp):
    # Regression: "I need access to the finance system" came back as gl.viewer
    d = run(idp, plan(["gl.viewer"]), text="I need access to the finance system.")
    assert d.outcome == State.NEEDS_INFO and "gl" in d.details[0]


@pytest.mark.parametrize("amount, unit, role, days", [(6, "months", "gl.editor", 180), (2, "weeks", "gl.editor", 14),
                                                      (1, "months", "payments.approver", 7), (None, None, "gl.editor", 180)])
def test_periods_are_converted_by_code_and_capped_by_risk(idp, amount, unit, role, days):
    # Regression: "for the next 6 months" once came back from the model as 6 days
    d = run(idp, plan([role], duration_amount=amount, duration_unit=unit))
    assert d.grants[0].days == days


def test_revoking_your_own_access(idp):
    assert run(idp, plan(["crm.user"], action="revoke")).outcome == State.REVOKED
    assert run(idp, plan(["payments.viewer"], action="revoke")).outcome == State.NO_CHANGE
