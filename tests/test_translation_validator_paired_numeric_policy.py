from scripts.translation_validator import validate_translation_chunk


def test_unmatched_translation_numbers_are_ignored():
    result = validate_translation_chunk(
        "样品长度为 10 nm。",
        "样品长度为 10 nm，另外记录了 20 nm。",
        provenance_mode=False,
    )
    assert result.missing_numbers == {}
    assert result.extra_numbers == {}
    assert result.is_valid


def test_unmatched_source_numbers_are_ignored():
    result = validate_translation_chunk(
        "样品长度为 10 nm，另一个样品为 20 nm。",
        "样品长度为 10 nm。",
        provenance_mode=False,
    )
    assert result.missing_numbers == {}
    assert result.extra_numbers == {}
    assert result.is_valid


def test_changed_value_at_aligned_position_is_reported():
    result = validate_translation_chunk(
        "样品长度为 10 nm。",
        "样品长度为 12 nm。",
        provenance_mode=False,
    )
    assert result.missing_numbers == {"10": 1}
    assert result.extra_numbers == {"12": 1}
    assert not result.is_valid


def test_unit_scale_change_at_aligned_value_is_reported():
    result = validate_translation_chunk(
        "样品长度为 10 nm。",
        "样品长度为 10 um。",
        provenance_mode=False,
    )
    assert result.unit_mismatches
    assert not result.is_valid
