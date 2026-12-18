import pytest

from agents._common import redact_operator, redact_personal


@pytest.mark.parametrize(
    "name",
    [
        "Yorkshire Water Services Ltd",
        "Acme Chemicals Limited",
        "BIG PLC",
        "Smith & Co LLP",
        "Leeds City Council",
        "Environment Agency",
        "The Coal Authority",
        "Leeds Teaching Hospitals NHS Trust",
        "University of York",
        "Acme Chemicals Ltd.",
    ],
)
def test_corporate_and_public_kept(name):
    assert redact_operator(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "John Smith",
        "J Smith t/a Smith Skips",
        "J Smith t/a Smith Skips Ltd",
        "Jane Doe trading as Doe Waste Limited",
        "Mr A Jones",
        "Smith & Sons",
        "Executors of the late J Bloggs",
        "",
        "   ",
        None,
        "Ltdx Haulage",  # 'ltd' only as a whole word
    ],
)
def test_individuals_and_unknowns_dropped(name):
    assert redact_operator(name) is None


def test_redact_personal_removes_contacts_and_signature():
    text = """Dear Requester,

Fire training at the site used AFFF foam in 2019.
Contact jane.smith@example.gov.uk or call 0113 496 0000 or +44 (0)7700 900123.
Tel: 01234 567890

Kind regards,

Jane Smith
Information Access Officer
Example Fire and Rescue Service

Reference EIR-2026-0042 sampled on 01/02/2024."""
    out = redact_personal(text)
    assert "AFFF foam in 2019" in out
    assert "jane.smith" not in out and "[email removed]" in out
    assert "496 0000" not in out and "7700 900123" not in out
    assert "01234" not in out
    assert "Jane Smith" not in out
    assert "Information Access Officer" not in out
    assert "Reference EIR-2026-0042 sampled on 01/02/2024." in out


def test_redact_personal_none():
    assert redact_personal(None) is None
