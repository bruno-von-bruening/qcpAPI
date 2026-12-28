"""The ordered rank selections produced by one ESP job and its comparisons."""

from orm_import.database_declaration import DMP_ESP_SRF, MOL_ESP_SRF, DMP_vs_DNS_ESP_SRF, MOL_vs_DNS_ESP_SRF


def trial_for(row):
    if isinstance(row, DMP_vs_DNS_ESP_SRF):
        return row.dmp_map
    if isinstance(row, MOL_vs_DNS_ESP_SRF):
        return row.mol_map
    return row


def selections(trial):
    # A distributed series includes its molecular sum at the center of nuclear charge.
    kinds = (False, True) if isinstance(trial, DMP_ESP_SRF) and trial.series else (isinstance(trial, MOL_ESP_SRF),)
    return tuple((molecular, mask) for molecular in kinds for mask in trial.rank_masks)


def stats_identity(trial, evaluation_id, molecular, mask):
    fields = dict(evaluation_id=evaluation_id, rank_mask=mask)
    if isinstance(trial, DMP_ESP_SRF):
        fields["molecular"] = molecular
    return fields
