from . import *
from pydantic_core import to_json
from sqlmodel import SQLModel
from qc_groups.groups_from_qcAPI import generate_tree
from orm_import.database_declaration import Group, Group_to_Group, Compound_to_Group, Molecular_Multipoles


class RecordQueryResult(BaseModel):
    """Serialized rows returned by /get, optionally grouped with linked rows."""

    record: list[dict | list[dict]]
    primary_keys: dict[str, str | tuple[str, ...]]
    sub_entries: dict = Field(default_factory=dict)


def dump_query_row(row):
    # SQLite JSON columns can reload a molecular expansion center as a list or legacy string.
    if isinstance(row, Molecular_Multipoles):
        row = row.validated()
    return row.model_dump()


def plain_scalar_table(model):
    """Only bypass model_dump when mapped columns already represent the public fields."""
    # Keep custom conversions and computed fields on the model path.
    decorators = model.__pydantic_decorators__
    if (issubclass(model, Molecular_Multipoles) or model.model_dump is not SQLModel.model_dump
            or model.model_computed_fields or decorators.field_serializers or decorators.model_serializers):
        return False

    # Require a one-to-one mapping in declared field order.
    scalar_types = (bool, int, float, str, bool | None, int | None, float | None, str | None)
    return list(model.model_fields) == model.__mapper__.column_attrs.keys() and all(
        field.annotation in scalar_types and not field.exclude and not getattr(field, "exclude_if", None)
        and not any(hasattr(item, "__get_pydantic_core_schema__") for item in field.metadata)
        for field in model.model_fields.values()
    )


def dump_scalar_table(session, model, filters):
    """Serialize a full table without retaining ORM instances or a second list of records."""
    # Reuse the normal filters and SQLAlchemy column result processors.
    names = tuple(model.model_fields)
    query = filter_db_query(model, filters).with_only_columns(*(getattr(model, key) for key in names))
    rows = session.execute(query.execution_options(yield_per=1000))

    # Consume the cursor during encoding, preserving the RecordQueryResult envelope.
    with rows:
        return to_json({
            "record": (dict(zip(names, row, strict=True)) for row in rows),
            "primary_keys": {model.__name__: get_primary_key_name(model)},
            "sub_entries": {},
        }, inf_nan_mode="null").decode()


@val_cal
def get_group_structure(session, messanger:message_tracker) -> Union[ message_tracker, List[dict] ]:
    """ Generate the group structure """
    try:
        messanger.start_timing()
        def get_ids(object_table):
            ids=session.exec(
                select( get_primary_key(object_table))
            ).all()
            return ids
        @val_cal
        def my_get(object:SQLModelMetaclass, messanger:message_tracker):
            messanger,obj = get_object(session, messanger, object, get_ids(object))
            return messanger, obj['entries']
        messanger,groups= my_get(Group, messanger)
        messanger,group_to_group= my_get(Group_to_Group, messanger)
        messanger,comp_to_group= my_get(Compound_to_Group, messanger)
    except Exception as ex: my_exception(f"Probelm in getting objects for tree", ex)

    try:
        messanger.start_timing()
        groups=generate_tree(groups, group_to_group, comp_to_group)
        messanger.stop_timing('Generate Tre')
        return messanger, groups
    except Exception as ex: my_exception(f"Problem in generating Tree", ex)



@val_cal
def get_object(
    session: session_meta, messanger:message_tracker, object_table: SQLModelMetaclass , ids: List[int|str], links: List[str]=[], filters:dict={}
)->Tuple[message_tracker,RecordQueryResult]:
    # Prepare connections links and merge

    try:
        messanger.start_timing()
        the_link_tabs    = [ get_object_for_tag(y) for y in links ]
        primary_keys = {tab.__name__: get_primary_key_name(tab) for tab in [object_table, *the_link_tabs]}

        # Get id mapper for the linked objects
        tree = get_connections(session, object_table) if the_link_tabs else {}
        for c in the_link_tabs:
            if not c.__name__ in tree.keys(): raise Exception(f"Could not map object {c.__name__} from object {object_table.__name__}") 
        paths=dict([ (c.__name__,tree[c.__name__]) for c in the_link_tabs])
        mapper=dict([ (name, get_mapper(session,path))  for name, path in paths.items() ])

        messanger.stop_timing('Construction of Links')

    except Exception as ex: my_exception(f"Problem in requested Merged tables:", ex)

    # Make query
    try:
        messanger.start_timing()

        query = filter_db_query(object_table, filters)
        if "all" not in ids:
            query = query.where(get_primary_key(object_table).in_(ids))
        results=session.exec(query).all()
        for i,r in enumerate(results):
            if issubclass(type(r), BaseModel):
                results[i]=dump_query_row(r)
            elif hasattr(r, "__iter__"):
                results[i]=[ dump_query_row(x) for x in r]
            else:
                raise Exception(f"Cannot handle type: {type(r)}")
            

        messanger.stop_timing(f"Getting result for main item (found {len(results)} entries)")
    except Exception as ex: my_exception(f"Problem in making query and executing it:", ex)

    # process results
    try:
        messanger.start_timing()


        if len(links)<1:
            new_results=results
        else:
            new_results=[]
            prim_key=get_primary_key_name(object_table)
            for r in results:
                id=r[prim_key]
                r={object_table.__name__:r}
                for l, the_link in zip(links, the_link_tabs):
                    mapp=mapper[the_link.__name__]                        
                    if not id in mapp.keys(): raise Exception(
                    f"Cannot find id_key (\'{prim_key}\' from {object_table.__name__}) {id} in mapper"+
                    f" for {the_link.__name__}: {mapp}")
                    sub_ids=mapp[id]
                    assert isinstance(l, str), f"Expected type of link to be string, got {l}"
                    r.update({l:[ dump_query_row(session.get(the_link, id)) for id in sub_ids]})
                new_results.append(r)

        return_di = RecordQueryResult(record=new_results, primary_keys=primary_keys)
        
        messanger.stop_timing(f"Finding links")
    except Exception as ex: my_exception(f"Problem in enriching results", ex)

    return messanger, return_di
                
