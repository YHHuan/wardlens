from wardlens.security.deidentify import Deidentifier, clean_clinical_headers


def test_urine_routine_keeps_dates_and_results_without_technicians_orderers_or_request_numbers():
    text = (
        "檢查名稱：Urine Routine\t開單醫師燈號：DR-123\t醫事檢驗師：測試員甲\n"
        "技師：測試員乙 開單日期：2026/11/15 檢驗時間：2026/11/16 07:30\n"
        "開立醫師：測試醫師\tREQ NO.: 7575789\t檢體：Urine\n"
        "REQ-1234567 | Ordered by: Synthetic Doctor | Report time: 2026/11/16 08:00\n"
        "測試 https://local.invalid/path?reqno=12345678\n"
        "Test Name\tResult\tUnit\tREQ\tTechnician\tOrderer\n"
        "Urine protein\t12.1\tmg/dL\tREQ1234\tTest Tech\tTest Dr\n"
    )
    cleaned, _ = clean_clinical_headers(text)
    for field in (
        "測試員",
        "DR-123",
        "測試醫師",
        "7575789",
        "REQ",
        "Synthetic Doctor",
        "https://",
        "Test Dr",
        "Test Tech",
    ):
        assert field not in cleaned
    for retained in (
        "Urine Routine",
        "開單日期：2026/11/15",
        "檢驗時間：2026/11/16 07:30",
        "檢體：Urine",
        "Report time: 2026/11/16 08:00",
        "Test Name\tResult\tUnit\nUrine protein\t12.1\tmg/dL",
    ):
        assert retained in cleaned
    assert clean_clinical_headers(cleaned) == (cleaned, ())


def test_request_fields_retain_ambiguous_clinical_endings_for_manual_review():
    raw = "REQ: XP-34 Unusual urine assay: positive"
    result = Deidentifier().deidentify(raw)
    assert "Unusual urine assay: positive" in result.text
    assert not result.safe_to_send
    for text in ("Frequency: 12345", "REQ 2026/10/31", "REQ 20261031/12", "FREQ1234567"):
        assert clean_clinical_headers(text) == (text, ())
