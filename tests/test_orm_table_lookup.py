import pytest
from sqlalchemy import inspect
from sqlmodel import Session, SQLModel, create_engine

from orm_import import database_declaration as tables
from orm_import.utils import get_object_for_tag, get_unique_tag, names, table_mapper
from util.sql_util import get_all_available_tables, get_links, make_tag_to_object_mapper


@pytest.mark.parametrize("name", ["part", "PARTITIONING", "ElectrostaticPartitioning",
                                 tables.ElectrostaticPartitioning.__tablename__])
def test_partitioning_names_resolve_to_one_model(name):
    assert get_unique_tag(name) == "partitioning"
    assert get_object_for_tag(name) is tables.ElectrostaticPartitioning


def test_partitioning_archive_names():
    # API and physical table names address the same file table.
    model = tables.ElectrostaticPartitioning_Run_Files
    for name in (model.__tablename__, "partitioning_run_files", "ElectrostaticPartitioning_Run_Files",
                 "partitioning_run_data"):
        assert table_mapper(name) is model
    with pytest.raises(ValueError, match="file table"):
        table_mapper("part")


def test_mapped_relationships_across_the_schema():
    # Resolve each relationship by its target model and list each physical table once.
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        models = get_all_available_tables(session)
        mapping = make_tag_to_object_mapper(session)
        assert len(models) == len(set(models))
        for model in models:
            aliases = names[get_unique_tag(model)]
            assert aliases[0] == model.__name__
            assert model.__tablename__ in aliases
            assert all(get_object_for_tag(alias) is model for alias in aliases)
            assert mapping[model.__tablename__] is model
            assert get_object_for_tag(model.__tablename__) is model
            # Native moments and moment_sets share a target. Visit each table once in declaration order.
            targets = [rel.mapper.class_ for rel in inspect(model).relationships]
            links = get_links(model, mapping)
            assert links == sorted(set(targets), key=targets.index)
        assert tables.ElectrostaticPartitioning_Run_Files in get_links(tables.ElectrostaticPartitioning, mapping)

        # A schema that defines run summaries must expose their SQL and ORM names through the API.
        summary = tables.ElectrostaticPartitioning.run_summary.property.mapper.class_
        assert get_object_for_tag("partitioning_run_summary") is summary
        assert summary in models

@pytest.mark.parametrize("suffix", ["", "_File", "_Stats", "_Run_Files", "_Run_Summary"])
def test_surface_family_spellings(suffix):
    # Expand each word independently while preserving the result-table suffix.
    for family in ("DNS_ESP_SRF", "DMP_vs_DNS_ESP_SRF", "MOL_vs_DNS_ESP_SRF"):
        model = get_object_for_tag(family + suffix)
        for density in ("DNS", "DENS", "DENSITY", "RHO"):
            for surface in ("SRF", "SURF", "SURFACE"):
                alias = family.replace("DNS", density).replace("SRF", surface) + suffix
                assert get_object_for_tag(alias.lower()) is model
    for family in ("DMP_ESP", "MOL_ESP"):
        assert get_object_for_tag(family + "_SRF" + suffix) is get_object_for_tag(family + "_SURFACE" + suffix)
    assert get_object_for_tag("DMP_ESP_Map" + suffix) is get_object_for_tag("DMP_ESP_SRF" + suffix)
    with pytest.raises(ValueError):
        get_object_for_tag("DESNITY_ESP_SURF" + suffix)


@pytest.mark.parametrize("suffix", ["", "_File", "_Run_Files", "_Run_Summary"])
def test_isodensity_mesh_spellings(suffix):
    mesh = get_object_for_tag("ISD_SRF" + suffix)
    assert mesh.__name__ == "ISD_SRF" + suffix
    assert get_object_for_tag("IsoDens_Surface" + suffix) is mesh
    assert get_object_for_tag("isosurf" + suffix) is mesh


@pytest.mark.parametrize("suffix", ["", "_Run_Files", "_Run_Summary"])
def test_kld_aliases(suffix):
    model = get_object_for_tag("KLD" + suffix)
    assert model.__name__ == "KLD" + suffix
    for alias in ("kld_calculation", "kld_clc"):
        assert get_object_for_tag(alias + suffix.lower()) is model


@pytest.mark.parametrize("family", ["DNS_ESP_SRF", "DMP_ESP_SRF", "MOL_ESP_SRF",
                                    "DMP_vs_DNS_ESP_SRF", "MOL_vs_DNS_ESP_SRF"])
def test_short_statistics_suffix(family):
    model = get_object_for_tag(family + "_Stats")
    assert get_object_for_tag(family.replace("DNS", "Density") + "_STA") is model
