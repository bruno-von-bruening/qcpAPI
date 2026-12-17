import pytest


def test_explicit_masks_respect_available_ranks():
    from orm_import.database_declaration import DMP_ESP_SRF
    from server_internal.populate.make_jobs_to_populate import selected_rank_mask

    # A source with ranks 1 and 2 has no monopole and cannot supply rank five.
    assert selected_rank_mask({"rank_mask": "max"}, 6, DMP_ESP_SRF) == 6
    assert selected_rank_mask({"rank_mask": 4}, 6, DMP_ESP_SRF) == 4
    for rejected in (0, 1, 32, True):
        with pytest.raises(ValueError):
            selected_rank_mask({"rank_mask": rejected}, 6, DMP_ESP_SRF)
