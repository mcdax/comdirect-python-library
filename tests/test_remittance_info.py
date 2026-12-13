"""Tests for :mod:`comdirect_client.remittance`.

The samples reproduce the exact *structure* of live API responses that were
cross-checked against the comdirect online banking web UI on 2026-04-11
(window widths, markers, padding, SEPA labels). All identifying content —
merchants, places, card numbers, references, mandate and creditor ids — has
been replaced by synthetic values of identical length. Each sample name
refers to the numbered samples in ``COMDIRECT_API.md`` §"`remittanceInfo`
parsing (Verwendungszweck)".
"""

from comdirect_client.remittance import parse

# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_none_returns_empty() -> None:
    result = parse(None, "BOOKED")
    assert result.buchungstext_lines == []
    assert result.end_to_end_reference is None
    assert result.mandate_reference is None
    assert result.creditor_id is None


def test_empty_string_returns_empty() -> None:
    assert parse("", "BOOKED").buchungstext_lines == []


def test_empty_booked_purpose_marker_only() -> None:
    """Sample 1 — anomalous 3-char payload ``'01 '`` seen in the wild."""
    result = parse("01 ", "BOOKED")
    assert result.buchungstext_lines == []


# ---------------------------------------------------------------------------
# Short (sub-window) booked payloads — used as smoke tests; still work
# because a single partial window is still parsed as chunk 01.
# ---------------------------------------------------------------------------


def test_short_booked_single_line() -> None:
    result = parse("01Payment for services rendered", "BOOKED")
    assert result.buchungstext_lines == ["Payment for services rendered"]


# ---------------------------------------------------------------------------
# Samples with the structure of live API data (content anonymized)
# ---------------------------------------------------------------------------


def test_sample_7_transfer_with_end_to_end_ref() -> None:
    """Sample #7 — Broker transfer, 3 × 37-char windows.

    Web UI shows Buchungstext = ``REF000000001`` and the SEPA label
    ``End-to-End-Ref.:`` is extracted into its own field.
    """
    raw = (
        "01REF000000001                       "
        "02End-to-End-Ref.:                   "
        "03e2e0000000000000000001             "
    )
    result = parse(raw, "BOOKED")
    assert result.buchungstext_lines == ["REF000000001"]
    assert result.end_to_end_reference == "e2e0000000000000000001"
    assert result.mandate_reference is None
    assert result.creditor_id is None


def test_sample_12_bank_fees_four_lines_no_sepa() -> None:
    """Sample #12 — monthly fee breakdown, 4 × 37-char windows, no labels."""
    raw = (
        "01Entgelt                            "
        "02Visa-Kreditkarte                   "
        "03Zeitraum: 01.03.2026               "
        "04bis 31.03.2026                     "
    )
    result = parse(raw, "BOOKED")
    assert result.buchungstext_lines == [
        "Entgelt",
        "Visa-Kreditkarte",
        "Zeitraum: 01.03.2026",
        "bis 31.03.2026",
    ]


def test_sample_16_card_transaction_collapses_double_space() -> None:
    """Sample #16 — Marketplace card transaction, 6 × 37-char windows.

    Verifies two critical behaviours:
    * chunks are NOT concatenated across windows (merchant wraps from
      ``ACME.COM BI`` into ``LL LU`` on the next line)
    * the raw double-space in ``'LL  LU'`` collapses to a single space
    """
    raw = (
        "01ACME Mktp DE*AB12C3DE4, ACME.COM BI"
        "02LL  LU                             "
        "03Karte Nr. 4000 00XX XXXX 0001      "
        "04Kartenzahlung                      "
        "05comdirect Visa-Debitkarte          "
        "062026-04-07 00:00:00                "
    )
    result = parse(raw, "BOOKED")
    assert result.buchungstext_lines == [
        "ACME Mktp DE*AB12C3DE4, ACME.COM BI",
        "LL LU",  # collapsed from raw 'LL  LU'
        "Karte Nr. 4000 00XX XXXX 0001",
        "Kartenzahlung",
        "comdirect Visa-Debitkarte",
        "2026-04-07 00:00:00",
    ]
    # Card trailer chunks are intentionally NOT promoted to dedicated fields
    # — the banking web UI keeps them inside Buchungstext.
    assert result.end_to_end_reference is None
    assert result.mandate_reference is None
    assert result.creditor_id is None


def test_sample_17_direct_debit_no_concatenation() -> None:
    """Sample #17 — Parking operator, merchant wraps across windows 01/02."""
    raw = (
        "01MUSTER PARKEN GMBH & CO, BEISPIEL  "
        "02DE                                 "
        "03Karte Nr. 4000 00XX XXXX 0002      "
        "04Kartenzahlung                      "
        "05comdirect Visa-Debitkarte          "
        "062026-04-01 00:00:00                "
    )
    result = parse(raw, "BOOKED")
    # BEISPIEL and DE stay as separate lines — no reassembly.
    assert result.buchungstext_lines[:2] == [
        "MUSTER PARKEN GMBH & CO, BEISPIEL",
        "DE",
    ]


def test_sample_20_exampleshop_full_sepa_metadata() -> None:
    """Sample #20 — PayPal direct debit with End-to-End + Mandate + Creditor."""
    raw = (
        "011000000000001/PP.0000.PP/. examples"
        "02hop, Ihr Einkauf bei exampleshop   "
        "03End-to-End-Ref.:                   "
        "041000000000001                      "
        "05CORE / Mandatsref.:                "
        "060MANDATE00001                      "
        "07Gläubiger-ID:                      "
        "08LU00ZZZ0000000000000000001         "
    )
    result = parse(raw, "BOOKED")
    assert result.buchungstext_lines == [
        "1000000000001/PP.0000.PP/. examples",
        "hop, Ihr Einkauf bei exampleshop",
    ]
    assert result.end_to_end_reference == "1000000000001"
    assert result.mandate_reference == "0MANDATE00001"
    assert result.creditor_id == "LU00ZZZ0000000000000000001"


# ---------------------------------------------------------------------------
# NOTBOOKED payloads (pending transactions)
# ---------------------------------------------------------------------------


def test_notbooked_single_chunk() -> None:
    """Sample #2-ish — pending card transaction, 2 × 35-char windows."""
    raw = "XYZ-Tankstelle Musterort DEU       " "2026-01-02T03:04:05                "
    result = parse(raw, "NOTBOOKED")
    assert result.buchungstext_lines == [
        "XYZ-Tankstelle Musterort DEU",
        "2026-01-02T03:04:05",
    ]


def test_notbooked_does_not_extract_sepa() -> None:
    """Pending transactions never have SEPA metadata extracted."""
    raw = "End-to-End-Ref.:                   some value                        "
    result = parse(raw, "NOTBOOKED")
    # Both chunks appear as Buchungstext; neither is treated as a label.
    assert result.end_to_end_reference is None
    assert len(result.buchungstext_lines) == 2
