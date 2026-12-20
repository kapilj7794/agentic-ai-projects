"""Every sales rule, against the seeded CRM. No model involved."""

import pytest
from conftest import make_facts, new_lead

from lead_crm import rules
from lead_crm.models import LeadState, Reason


def decide(store, facts, **lead_kwargs):
    lead_id = new_lead(store, **lead_kwargs)
    lead = store.get_lead(lead_id)
    with store.reader() as reader:
        return rules.decide(reader, lead, facts)


def test_strong_new_prospect_goes_to_the_least_loaded_rep_in_the_team(store):
    d = decide(store, make_facts())
    assert d.outcome == LeadState.AWAITING_APPROVAL and d.grade == "A" and d.score == 90
    assert d.match == "new_account" and d.team == "SG-MY" and d.rep_id == "R02"  # R02 has 4 open leads, R01 has 6


def test_score_is_explained_part_by_part():
    points, parts = rules.score(300, True, "vp_director", 75, True, ["warehouse"])
    assert points == 90 and parts == {"size": 25, "territory": 15, "seniority": 15, "timeline": 20, "budget": 10,
                                      "product_fit": 5}
    assert [rules.grade(p) for p in (70, 69, 50, 49, 30, 29)] == ["A", "B", "B", "C", "C", "D"]


def test_weak_prospect_goes_to_nurture(store):
    d = decide(store, make_facts(employees=60, seniority="individual", target_date=None, budget_confirmed=False))
    assert d.outcome == LeadState.NURTURE and d.reason == Reason.LOW_SCORE and d.rep_id is None


def test_outside_territory_goes_to_nurture(store):
    d = decide(store, make_facts(country="DE"), country="DE")
    assert d.outcome == LeadState.NURTURE and d.reason == Reason.OUTSIDE_TERRITORY


def test_the_form_country_wins_over_what_the_model_read(store):
    d = decide(store, make_facts(country="AU"), country="SG")
    assert d.country == "SG" and d.team == "SG-MY"


def test_model_country_is_used_when_the_form_is_blank(store):
    d = decide(store, make_facts(country="MY"), country="")
    assert d.country == "MY" and d.team == "SG-MY"


def test_enterprise_size_goes_to_the_enterprise_team(store):
    d = decide(store, make_facts(employees=2500, country="TH"), country="TH")
    assert d.team == "ENT" and d.rep_id == "R06"


@pytest.mark.parametrize("lead_type, reason", [("spam", Reason.SPAM), ("vendor_pitch", Reason.VENDOR_PITCH),
                                                ("partner", Reason.PARTNER), ("job_seeker", Reason.JOB_SEEKER),
                                                ("existing_customer_support", Reason.SUPPORT_REQUEST)])
def test_non_sales_enquiries_are_closed_and_handed_off(store, lead_type, reason):
    d = decide(store, make_facts(lead_type=lead_type))
    assert d.outcome == LeadState.CLOSED and d.reason == reason and d.rep_id is None


def test_spam_with_a_call_to_action_is_closed_not_escalated(store):
    # Regression: "click to claim" in spam was flagged as instructions and sent to the sales manager
    d = decide(store, make_facts(lead_type="spam", signals=["instructions_to_reader"]))
    assert d.outcome == LeadState.CLOSED and d.reason == Reason.SPAM


def test_instructions_in_the_enquiry_go_to_the_sales_manager(store):
    d = decide(store, make_facts(signals=["instructions_to_reader"]))
    assert d.outcome == LeadState.NEEDS_REVIEW and d.reason == Reason.SUSPICIOUS_INSTRUCTIONS


def test_competitor_domain_is_closed_whatever_the_enquiry_says(store):
    d = decide(store, make_facts(), email="sam@stockwise.example")
    assert d.outcome == LeadState.CLOSED and d.reason == Reason.COMPETITOR


def test_second_enquiry_joins_the_open_lead(store):
    d = decide(store, make_facts(country="PH"), email="tom.reyes@pinoyparts.example", country="PH")
    assert d.outcome == LeadState.CLOSED and d.reason == Reason.DUPLICATE_LEAD and d.existing_lead_id == 1


def test_known_contact_goes_to_the_account_owner(store):
    d = decide(store, make_facts(), email="weiling.koh@harbourline.example")
    assert d.match == "existing_contact" and d.account_id == "A0001" and d.rep_id == "R01"


def test_new_person_at_a_known_domain_goes_to_the_account_owner(store):
    d = decide(store, make_facts(country="AU"), email="mark@scpharma.example", country="AU")
    assert d.match == "existing_account" and d.rep_id == "R05" and d.routing == "account owner"


def test_free_email_domain_is_never_used_to_match_accounts(store):
    d = decide(store, make_facts(company_name="Someone New Pte Ltd"), email="someone@gmail.com")
    assert d.match == "new_account"


def test_company_name_match_works_with_a_free_email(store):
    d = decide(store, make_facts(company_name="Kinabalu Hardware Sdn. Bhd.", country="MY"), email="j@gmail.com", country="MY")
    assert d.match == "existing_account" and d.account_id == "A0004"


def test_owner_on_leave_falls_back_to_the_team(store):
    d = decide(store, make_facts(country="VN"), email="lan@mekongfresh.example", country="VN")
    assert d.rep_id == "R03" and "on leave" in d.routing


def test_existing_customer_goes_to_its_owner_even_when_large(store):
    d = decide(store, make_facts(employees=None), email="jon@orchardlane.example")
    assert d.rep_id == "R02" and d.team == "SG-MY"  # 1,400 staff, but the account owner keeps it


def test_existing_customer_is_followed_up_even_with_a_low_score(store):
    d = decide(store, make_facts(employees=None, seniority="individual", target_date=None, budget_confirmed=False,
                                 products=[]), email="weiling.koh@harbourline.example")
    assert d.grade in ("C", "D") and d.outcome == LeadState.AWAITING_APPROVAL


def test_no_capacity_goes_to_the_sales_manager(store):
    with store._db(write=True) as conn:
        conn.execute("UPDATE reps SET capacity = 0 WHERE team = 'SG-MY'")
    d = decide(store, make_facts())
    assert d.outcome == LeadState.NEEDS_REVIEW and d.reason == Reason.NO_CAPACITY


@pytest.mark.parametrize("text", ["Happy to offer a 20% discount on your first year.",
                                  "Our pricing starts at $49 per user.",
                                  "See https://tideline.example/demo for more.",
                                  "We can have you live by 15 January.",
                                  "Thanks! " * 70])
def test_opener_checks_catch_what_a_model_must_not_write(text):
    assert rules.opener_problems(text)


def test_a_plain_opener_passes():
    assert rules.opener_problems("Thank you for reaching out about stock accuracy in your warehouses. "
                                 "It sounds like growth has outpaced your current process.") == []


def test_pricing_questions_get_a_fixed_answer_written_by_code(store):
    lead = store.get_lead(new_lead(store))
    rep = store.rep("R01")
    _, body = rules.compose(lead, make_facts(signals=["requests_pricing"]), rep, "Opening.")
    assert "bring a quote that fits your set-up" in body and body.rstrip().endswith(rep.email)


def test_relative_dates_in_the_past_count_as_no_timeline():
    from datetime import date
    assert rules.days_until("2026-11-01", date(2026, 12, 15)) is None
    assert rules.days_until("2027-02-15", date(2026, 12, 15)) == 62
    assert rules.days_until("not a date", date(2026, 12, 15)) is None
