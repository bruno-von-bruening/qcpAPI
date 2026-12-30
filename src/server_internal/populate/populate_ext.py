from orm_import.qcAPI_database import RecordStatus
from . import *
from .util import get_ids_for_object, message_tracker, counter, get_rows, track_ids, population_summary

#def populate_conformation(session, conformations):
#    count=counter()
#    id_tracker=track_ids()
#    for conformation in conformations:
#        try:
#            def make_compound(conformation):
#                try:
#                    key='compound'
#                    compound=conformation[key]
#                    del conformation[key]
#
#                    #inchi, inchi_key, source, comments=[ compound[x] for x in ['inchi','inchikey','source','comments'] ]
#                    compound.update({'elements':conformation['species']})
#
#                    the_compound=session.get(Compound, compound['inchikey'])
#                    if the_compound is None:
#                        the_compound=create_record(session, Compound, compound)[0]
#                    else:
#                        raise Exception(f"Unexpectdelty found object of type {Compound.__name__} for"+
#                                f" key=\"{compound['inchikey']}\": Cannot overwrite/update object yet.")
#                except Exception as ex:
#                    raise Exception(analyse_exception(ex))
#
#                return the_compound
#
#            comp=make_compound(conformation)
#            compound_id=comp.inchikey
#            elements=conformation['species']
#
#            # make conformation
#            elements=conformation['species']
#            coordinates=conformation['coordinates']
#            new_conf=dict(compound_id=compound_id, elements=elements, coordinates=coordinates)
#            conf=create_record(session, Conformation, new_conf)[0]
#
#            count.populated +=1
#            id_tracker.add_successful(conf.id)
#        except Exception as ex:
#            raise Exception(analyse_exception(ex))
#            count.failed +=1
#    return {'ids':id_tracker, 'counts':count}
        



@validate_call
def populate_part(session, method, wave_function_ids: str | List, basis:str|None=None):
    ids=[]
    if isinstance(wave_function_ids, str):
        if wave_function_ids.lower()=='all':
            wave_function_ids=session.exec(select(Wave_Function.id).where(Wave_Function.status == RecordStatus.succeeded)).all()
        else:
            raise Exception(f"Unkonw code for ids: {wave_function_ids}")
    elif isinstance(wave_function_ids, list):
        pass
    else:
        raise Exception(f"Unkown type {type(wave_function_ids)}")

    for id in wave_function_ids:
        old_part=session.get(Wave_Function, id)

        new_part=ElectrostaticPartitioning(wave_function_id=id, method=method, basis=basis)
        session.add(new_part)
        session.commit()
        ids.append(new_part.id)
    return {'message': "Data inserted succesfully", "ids": ids}

def populate_isodens_surf(session, grid_pairs, ids=None):
    """Filtering inside this function does not make so much sense --> should be put in a utility anywar, 
    take the ids and load them """
    try:
        if isinstance(ids, type(None)):
            ids=get_ids_for_object(session,Wave_Function)
        assert isinstance(grid_pairs, (list,np.ndarray)), f"Expected list type"
        assert isinstance(grid_pairs[0], (tuple,list)), f"Expexcted list of tuples or lists, got {type(grid_pairs[0])}"
        
        for wfn_id in ids:
            for isod, spac in grid_pairs:
                surf=ISD_SRF(wave_function_id=wfn_id, iso_density=isod, spacing=spac, algorithm='marching_cubes',
                        num_vertices=-1, num_faces=-1)
                session.add(surf)
        session.commit()
    except Exception as ex: my_exception(f"Failure in {populate_isodens_surf}:", ex)

def populate_esprho(session, surf_ids, wfn_ids=None):
    """ """
    try: 
        if isinstance(surf_ids, type(None)):
            surf_ids=get_ids_for_object(session,ISD_SRF)
        if not wfn_ids is None: raise Exception(f"Supplied wave function ids but their handling is not yet implemented.")
        wfn_ids= [ session.get(ISD_SRF, id).wave_function.id for id in surf_ids ]
        
        assert len(surf_ids)==len(wfn_ids)
        dicts=[]
        for surf_id,wfn_id in zip(surf_ids, wfn_ids):
            dicts.append(dict(
                wave_function_id=wfn_id, 
                surface_id=surf_id,
                density_grid='insane',
            ))
        # ids not yet implemented in function
        create_record(session, DNS_ESP_SRF, dicts, commit=True)
    except Exception as ex: my_exception(f"Failure of {populate_esprho}:", ex)

def populate_espdmp(session, surf_ids, part_ids, method=None):
    """ """
    messager=message_tracker()
    try:
        if surf_ids is None:
            # Get wfn
            wfn_ids=get_ids_for_object(session, Wave_Function)
            messager.add_message(
                f"Since no surface ids where provided this routine will find them over the {Wave_Function.__name__} object."+
                f"Found {len(wfn_ids)} {Wave_Function.__name__}"
            )
        else:
            surfaces = [session.get(ISD_SRF, key) for key in surf_ids]
            assert all(surface is not None for surface in surfaces)
            wfn_ids = {surface.wave_function_id for surface in surfaces}
            messager.add_message(f"You provided {len(surf_ids)} valid surface ids")
    except Exception as ex: my_exception(f"Problem in getting input", ex)


    # Get two objects that are related over the wave function: surface and maps
    def get_crosses(wfn_ids):
        crosses=[]
        # For every wave function get the product between all of its multipoles and surfaces!
        for wfn_id in wfn_ids:
            surf_ids=get_rows(session, ISD_SRF, selection=['primary_key','status'], filter_args={'wave_function_id':wfn_id})
            part_ids=get_rows(session, ElectrostaticPartitioning, selection=['primary_key','status'], filter_args={'wave_function_id':wfn_id})
            for surf_id, surf_converged in surf_ids:
                for part_id,part_converged in part_ids:
                    cross={'surf_id':surf_id,'part_id':part_id, 'surf_converged':surf_converged,'part_converged':part_converged}
                    crosses.append(cross)
        return crosses
    try:
        crosses = get_crosses(wfn_ids)
        if surf_ids is not None:
            crosses = [cross for cross in crosses if cross['surf_id'] in surf_ids]
    except Exception as ex:
        raise Exception(f"Error in generation pairs between surfaces and partitionings for multipolar esp: {analyse_exception(ex)}")

    try:
        the_count=counter()
    except Exception as ex:
        raise Exception(f"Error in counter initializaiton of counter: {analyse_exception(ex)}")

    try:
        DMP=DMP_ESP_SRF
        keys=['partitioning_id','surface_id','ranks']
        comps=get_rows(session, DMP_ESP_SRF, selection=keys)
        comps=[ dict([(k,v) for k,v in zip(keys,c)]) for c in comps]


        there=[]
        for cross in crosses:
            surf_id,part_id,surf_converged,part_converged=[ cross[k] for k in ['surf_id','part_id','surf_converged','part_converged']]
            if part_converged != RecordStatus.succeeded or surf_converged != RecordStatus.succeeded:
                the_count.prerequisites_not_met+=1
                continue
            else:
                new_di={'partitioning_id':part_id, 'surface_id': surf_id}
                def check_equal(comps, new_di):
                    # in the database I acciedetally read an integer in as a string
                    return [ c for c in comps if all([str(c[k])==str(new_di[k]) for k in new_di.keys() ])]
                dics=check_equal(comps, new_di)
                for max_rank in range(5):
                    new_di.update({'ranks':f"max{max_rank}"})
                    found=check_equal(dics, new_di)

                    if len(found)>0:
                        already_there=True
                    else:
                        already_there=False

                
                    #query=select(DMP_ESP_SRF)
                    #for k,v in new_di.items():
                    #    query=query.where(getattr(DMP_ESP_SRF, k)==v)
                    ## Check if there is already a map with the same content
                    #already_there=any([x.status for x in session.exec(query).all()])
                
                    if not already_there:
                        create_record(session, DMP_ESP_SRF, new_di, commit=False)
                    there.append(already_there)
        messager.add_message([
            f"Records that where already there: {len([t for t in there if t])}",
            f"Records created: {len([t for t in there if not t])}"
        ])
        session.commit()
        return {'message':messager.message}
    except Exception as ex:
        raise Exception(f"Error in generating object: {analyse_exception(ex)}")

@validate_call
def populate_espcmp(session, espdmp_ids:List[int|str]|None=None, espwfn_ids:List[int|str]|None=None):
    """
    
    """
    messanger=message_tracker()

    if espdmp_ids is not None or espwfn_ids is not None:
        raise Exception(f"Did not implement active reading of the method yet")

    object  = DMP_vs_DNS_ESP_SRF
    surf    = ISD_SRF
    dmp_tab = DMP_ESP_SRF
    rho_tab = DNS_ESP_SRF
    dmp_vs_rho_tab = DMP_vs_DNS_ESP_SRF

    # Get surface ids
    try:    
        surf_ids=get_ids_for_object(session, surf)
        messanger.add_message(f"Found {len(surf_ids)} surfaces that will be queried.")
    except Exception as ex: my_exception(f"Problem in getting information from {surf.__name__}", ex)

    # Get crosses
    try:
        start=time.time()
        crosses=[]
        for surf_id in surf_ids:
            dmp_ids = get_rows(session, dmp_tab, selection=['primary_key','status'] , filter_args={'surface_id':surf_id})
            rho_ids = get_rows(session, rho_tab, selection=['primary_key','status'] , filter_args={'surface_id':surf_id})

            for dmp_id, dmp_converged in dmp_ids:
                for rho_id, rho_converged in rho_ids:
                    crosses.append([surf_id, dmp_id, rho_id, dmp_converged, rho_converged])
        messanger.add_message(f"Found {len(crosses)} combinations of Multipolar and Density Maps")
    except Exception as ex: my_exception(f"Failure in generating the pairs of previos objects:", ex)

    # Will
    try:
        start=time.time()
        cmp_keys=[get_primary_key_name(dmp_vs_rho_tab),'dmp_map_id','rho_map_id','status']
        existing_cmp=get_rows(session, dmp_vs_rho_tab, selection=cmp_keys)

        rows_there=[]
        rows_failed=[]
        rows_new=[]
        rows_no_dmp=[]
        rows_no_rho=[]
        rows_no_both=[]
        for  cross in crosses:
            surf_id,dmp_id, rho_id, dmp_converged, rho_converged = cross

            if dmp_converged != RecordStatus.succeeded and rho_converged != RecordStatus.succeeded:
                rows_no_both.append(cross)
            elif dmp_converged != RecordStatus.succeeded:
                rows_no_dmp.append(cross)
            elif rho_converged != RecordStatus.succeeded:
                rows_no_rho.append(cross)
            else:
                found=[ x  for x in existing_cmp if x[1]==dmp_id and x[2] ==rho_id]
                already_there= ( len(found)>0 )
                if already_there:
                    if any([x[3] == RecordStatus.succeeded for x in found]):
                        rows_there.append(cross)
                    else:
                        rows_failed.append(cross)
                else:
                    rows_new.append(cross)

        messanger.add_message([
                f"Filtered out existing entries (took {time.time()-start:.2f} [s]):",
                f"Prerequisites not met: no_dmp={len(rows_no_dmp)}, no_rho={len(rows_no_rho)}, both={len(rows_no_both)}",
                f"Already existing and converged: {len(rows_there)}",
                f"Already existing but not converged: {len(rows_failed)}",
                f"New combinations: {len(rows_new)}",
        ])
    except Exception as ex: my_exception(f"Failure in generating the pairs of previos objects {messanger.message}:", ex)

    # Go through the crosses
    try:
        new_dicts=[ dict(dmp_map_id=dmp_id, rho_map_id=rho_id)
            for surf_id,dmp_id,rho_id, dmp_converged, rho_converged in rows_new+rows_failed ]
        create_record(session, DMP_vs_DNS_ESP_SRF, new_dicts, commit=True)
    except Exception as ex: my_exception(f"Error creating rows for table {object.__name__}:\n {messanger.message}",ex)

    return {'message': messanger.message}

@validate_call
def populate_group(session, groups:List[dict|SQLModel]):
    from fastapi import HTTPException
    from qc_groups.groups import node
    from sqlalchemy.exc import IntegrityError

    # Insert all group definitions before their edges so input order is immaterial.
    if not groups:
        raise HTTPException(422, "Provide a nonempty list of groups")
    if not session.info.get("population_preview"):
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    created, existing = [], []
    try:
        nodes = [node.model_validate(data) for data in groups]
        for entry in nodes:
            saved = session.get(Group, entry.id)
            if saved is None:
                session.add(Group(id=entry.id, name=entry.name))
                created.append(entry.id)
            elif saved.name != entry.name:
                raise ValueError(f"Group {entry.id} already has the name {saved.name}")
            else:
                existing.append(entry.id)
        session.flush()

        # Store each membership once, including edges described from either end.
        for entry in nodes:
            edges = [(Group_to_Group, dict(upper_group_id=entry.id, lower_group_id=key)) for key in entry.lower]
            edges.extend((Group_to_Group, dict(upper_group_id=key, lower_group_id=entry.id)) for key in entry.upper)
            edges.extend((Compound_to_Group, dict(group_id=entry.id, compound_id=key)) for key in entry.leaves)
            for model, fields in edges:
                if session.exec(select(model).filter_by(**fields)).first() is None:
                    session.add(model(**fields))
        session.commit()
    except (ValueError, IntegrityError) as error:
        session.rollback()
        raise HTTPException(422, str(error)) from error
    return {"ids": {"succeeded": created, "omitted": existing},
            "message": population_summary(Group, len(created), len(existing))}


@val_call
def pop_dispol(session:Session, wave_function_ids='all',partitioning_ids='all'):
    """ Populate Distributed Polarisabilties 
    Each table originates from a cross between a partitioning and a wave function (ideally a wave function response)
    The wave function and partitioning should be related. This is automatically obeyed through this function.
    """
    try:
        messanger=message_tracker()
        count=counter()
        id_tracker=track_ids()

        the_object=Distributed_Polarisabilities

        # Get available ids for objects
        ref_objects=[Wave_Function, ElectrostaticPartitioning]
        ref_ids=[ wave_function_ids, partitioning_ids]
        ref_ids_filt=[]
        for ref_object, ids in zip(ref_objects, ref_ids):
            messanger.start_timing()
            ref_ids_filt+=[ get_ids_for_table(session,ref_object, ids) ]
            messanger.stop_timing(f"Filter ids for {str(ref_object)}")

        try: # build relationship tree for wave function
            tree=get_connections(session,ref_objects[0])
            for c in [ ref_objects[1] ]:
                if not c.__name__ in tree.keys(): raise Exception(f"Could not map object {c.__name__} from object {object_table.__name__}") 
            paths=dict([ (c.__name__,tree[c.__name__]) for c in [ref_objects[1]]])
            from util.sql_util import get_mapper
            mapper=dict([ (name, get_mapper(session,path))  for name, path in paths.items() ])
        except Exception as ex: my_exception(f"Could not build table relationship tree for {ref_objects[0]}:", ex)

        try: # populate ids
            cross_ids=[]
            the_mapper=mapper[ref_objects[1].__name__]
            for wfn_id in ref_ids_filt[0]:
                if wfn_id in the_mapper.keys():
                    part_ids=the_mapper[wfn_id]
                    assert all([part_id in ref_ids_filt[1] for part_id in part_ids])
                    cross_ids+=[ (wfn_id, part_id) for part_id in part_ids ]
                else:
                    id_tracker.add_prerequisites_not_met(wfn_id)
            
            new_objs=[]
            for (wfn_id, part_id) in cross_ids:
                kwargs=dict(
                    wave_function_id=wfn_id,
                    partitioning_id=part_id,
                )
                new_objs+=[the_object(**kwargs).model_dump()]
        except Exception as ex: my_exception(f"Could not generate id combination:", ex)

        try:
            messanger.start_timing()
            index_groups, uniques = get_duplicate_entries(session, the_object)
            messanger.stop_timing(f"Finding duplicates")

            messanger.start_timing()
            defining_keys, defining_vals=get_defining_attributes(the_object)
            indices=list(range(len(new_objs)))
            new_attributes=np.array([ [ obj[x] for x in defining_keys] for obj in new_objs ])

            duplicates=[ i for i,x in enumerate(new_attributes.tolist()) if x in uniques.tolist() ]
            count.already_there+=len(duplicates)

            unique_news=[ i for i in range(len(new_objs)) if i not in duplicates]
            new_objs_filtered=[ new_objs[i] for i in unique_news ]            

            messanger.stop_timing(f"Referencing new keys against duplicates")
        except Exception as ex: my_exception(f"Could not check for dubplicates:", ex)

            
        try: # Populate
            response=generic_populate(session, the_object, new_objs_filtered, messanger=messanger, count=count, id_tracker=id_tracker)
        except Exception as ex: my_exception(f"Failure in populating {the_object}:", ex)

        return response
    except Exception as ex: my_exception(f"Problem in populationg Distributed Polarisabilities",ex)
