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
            assert get_links(model, mapping) == [rel.mapper.class_ for rel in inspect(model).relationships]
        assert tables.ElectrostaticPartitioning_Run_Files in get_links(tables.ElectrostaticPartitioning, mapping)

        # A schema that defines run summaries must expose their SQL and ORM names through the API.
        summary = tables.ElectrostaticPartitioning.run_summary.property.mapper.class_
        assert get_object_for_tag("partitioning_run_summary") is summary
        assert summary in models
