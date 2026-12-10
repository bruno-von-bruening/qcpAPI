from pathlib import Path
from shlex import join

from . import *
from .run_partitioning import read_distributed_moments

@validate_call
def modify_cks(cks_file:file, heavy_Z:int=11):
    params={
        'W-EPS': 0.03, # for aVQZ: Brom is 0.032, and silicon 0.01!
    }

    Lines=open(cks_file,'r').readlines()

    new_Lines=[] ; _basis=False ; _check_sfun=False
    for line in Lines:
        if line.strip().upper().startswith("W-EPS"):
            ar=line.split() ; ar[2]=f"{params['W-EPS']}" ; line=" "*4+" ".join(ar)+'\n'
        elif line.strip().upper().startswith("BASIS AUX") or \
                line.strip().upper().startswith("BASIS ATOM-AUX") :
            _basis=True 
        # In case we are in the basis block
        elif _basis:
            if _check_sfun:
                _check_sfun=False
                if line.strip().upper().startswith("SYMMETRY"):
                    line=f"! {line}"

            if line.strip().upper().startswith("END"):
                _basis=False
            elif line.strip().startswith("#include-camcasp basis/auxiliary/ISA/set2"):
                at=re.search(r'[A-Z][a-z]?',line.split('/')[-1]).group()
                if element_symbol_to_nuclear_charge(at) >=heavy_Z:
                    line=f"! {line}"
                    _check_sfun=True
            elif line.strip().startswith("#include-camcasp basis/auxiliary/aug-cc-pV"):
                at=re.search(r'[A-Z][a-z]?',line.split('/')[-1]).group()
                # For bromine
                if element_symbol_to_nuclear_charge(at)==35:
                    line=6*' '+f"#include-camcasp basis/auxiliary/ISA/test_Bromine/Br\n"
        new_Lines.append(line)
    open(cks_file,'w').writelines(new_Lines)

from typing import Literal

def escape_sequences(input:List[str]):
    mapper={
        '__hyph__':'-',
        '__dot__':'.',
    }
    def has_mod(word):
        if word.endswith('__hash__'):
            return f"#{word.replace('__hash__','')}"
        else:
            return None
    def is_plain(word):
        if word.endswith('__plain__'):
            return f""
        else:
            return None
    
    new_list=[]
    for i in input:
        for k,v in mapper.items():
            i=i.replace(k,v)
        
        for word in i.split():
            if not has_mod(word) is None:
                i=i.replace(word,has_mod(word))
            if not is_plain(word) is None:
                i=i.replace(word,is_plain(word))
        
        new_list.append(i)
    return new_list

class camcasp_global(BaseModel):
    Units: List[str]=['Bohr','Degrees','Hartree']
    Overwrite: Literal['Yes','No']='Yes'
    def make_block(self):
        return escape_sequences(['Global',f"Units {' '.join(self.Units)}", f"Overwrite {self.Overwrite}", 'End'])
class camcasp_molecule(BaseModel):
    NAME: str
    I__dot__P__dot__: float|None =None
    HOMO: float|None = None
    coordinates__plain__: str
    def make_block(self):
        opts=[]
        for x in ['I__dot__P__dot__','HOMO']:
            if not getattr(self, x) is  None:
                opt+=[ f"{x} {getattr(self,x)} a.u."]
        return escape_sequences([f"Molecule {self.NAME}",*opts, self.coordinates__plain__,'End'])
class camcasp_run_type(BaseModel):
    type__plain__: str='Properties'
    Molecule: str
    Main__hyph__Basis: str='aug-cc-pVTZ TYPE MC'
    Aux__hyph__Basis: str='aug-cc-pVTZ   Type  MC   Spherical   Use-ISA-Basis'
    AtomAux__hyph__Basis: str='aug-cc-pVQZ   Type  MC   Spherical   Use-ISA-Basis'
    ISA__hyph__Basis: str='set2   Min-S-exp-H = 0.0'

    Func: str='pbe0'
    Kernel: str='ALDA+CHF'
    SCF__hyph__code: str='psi4'

    File__hyph__Prefix: str
    
    METHOD__hash__: str='isa-A_v1'
    def make_block(self):
        return escape_sequences(['Run-Type']+[ f"{k} {v}" for k,v in self.model_dump().items() ]+['End'])

class camcasp_config(BaseModel):
    jobname: str
    Title: str='Dummy_Title'
    Global: camcasp_global
    Molecule: camcasp_molecule
    Run__hyph__Type: camcasp_run_type
    def __init__(self, jobname=None, *args, molecule_name:str='Dummy_Molecule', **kwargs, ):
        kwargs.update({'jobname':jobname})

        for x in ['Global','Molecule','Run__hyph__Type']:
            if not x in kwargs.keys():
                kwargs.update({x:{}})
        kwargs['Molecule'].update({'NAME':molecule_name})
        kwargs['Run__hyph__Type'].update({'Molecule':molecule_name})
        
        if not 'File__hyph__Prefix' in kwargs['Run__hyph__Type'].keys():
            kwargs['Run__hyph__Type']['File__hyph__Prefix']=jobname
        if not jobname is None:
            kwargs.update({'Title':jobname})

        super().__init__(*args,**kwargs)
    def make_input_file(self, filename:str|None=None):
        """ writes the config into a clt input file  """

        # Care about filename
        if filename is None:
            filename=self.jobname+'.clt'
        filename=filename.replace('.clt','')+'.clt'

        # get all the blocks
        content=[]
        for x in [self.Global, self.Molecule, self.Run__hyph__Type]:
            content+=['']+x.make_block()
        # add the frame of the body
        Body=[f"Title {self.Title}",'',*content, '','Finish']
        content='\n'.join([b.strip('\n') for b in Body])+'\n'

        # Dump to file
        with open(filename, 'w') as wr:
            wr.write(content)
        return filename


def prepare_camcasp_checkpoint(job_tag, method, checkpoint, *, driver, reader, molecule_name, basis=None, ifexists="abort"):
    """Set up the requested CamCASP method and supply the orbitals from the checkpoint."""
    # Use the same CLUSTER method definitions for GDMA and BS-ISA.
    geom = geometry(str(checkpoint))
    method_file = {"GDMA": "GDMA", "BSISA": "isa-A_v1"}[method]
    camcasp_config(
        jobname=job_tag, molecule_name=molecule_name,
        Molecule={"coordinates__plain__": geom.camcasp_coordinates_string},
        Run__hyph__Type={"METHOD__hash__": method_file},
    ).make_input_file()
    run_shell_command(join([*driver, job_tag, "--setup", "--ifexists", ifexists]),
                      stdout_file="setup.out", stderr_file="setup.err")

    # Replace CLUSTER's template orbitals and basis with those in the supplied FCHK.
    prefix = Path(job_tag) / job_tag
    run_shell_command(join([*reader, str(checkpoint), "--prefix", f"{prefix}-A",
                            "--sites", f"{prefix}.sites", "--dalton"]),
                      stdout_file="orbitals.out", stderr_file="orbitals.err")
    cks = prefix.with_suffix(".cks")
    modify_cks(str(cks), heavy_Z=11)
    if basis is not None:
        template = cks.read_text()
        if f"#include {job_tag}-A.basis" not in template:
            raise ValueError("Expected the CamCASP main basis to come from the checkpoint")
        cks.write_text(re.sub(r"(?im)^TITLE Basis: .*?$", lambda _: f"TITLE Basis: {basis}", template))
    return geom


def run_gdma(python, driver, tracker, record, *, checkpoint, basis):
    """Run the revised DMA method with the checkpoint supplied by the client."""
    files, children = {}, {}
    try:
        # Prepare the checkpoint through the shared CamCASP calculation setup.
        if json.loads(record.settings):
            raise ValueError(f"Unsupported GDMA settings: {record.settings}")
        command = [python, driver, "runcamcasp"]
        geom = prepare_camcasp_checkpoint("dma", "GDMA", checkpoint, driver=command,
                             reader=[python, driver, "readfchk"], molecule_name="dma", basis=basis)
        run_shell_command(join([*command, "dma", "--restart", "--cores", str(tracker.num_threads or 1),
                                "--scratch", str(Path.cwd())]), stdout_file="gdma.out", stderr_file="gdma.err")

        # The revised (switch 3) punch file is the distributed-moment result.
        moment_file = Path("dma/OUT/DMA_Z3_L5.mom").resolve()
        moments = read_distributed_moments(moment_file, record.id, site_geometry=geom)
        if max(moments.ranks) < 5 and re.search(r"\bRank\s+5\b", moment_file.read_text(), re.I):
            tracker.add_warning("GDMA rank 5 is preserved in the MOM file. Distributed_Multipoles stores ranks 0–4.")
        children[Distributed_Multipoles.__name__] = moments
        files[MOM_File.__name__] = str(moment_file)
        record.status = RecordStatus.succeeded
    except Exception as exc:
        tracker.add_error(f"Could not complete GDMA: {exc}")
        record.status = RecordStatus.failed
    return tracker, job_results(record=record, run_data=my_run_data(run_directory=tracker.working_dir),
                                sub_entries=children, files_for_entries=files)


@validate_call
def prepare_input(jobname, method, camcasp_path: directory, fchk_file: temporary_file, molecule_name: str = "The_Molecule"):
    # This caller owns its downloaded temporary file and uses the installation's native scripts.
    bin_dir = Path(camcasp_path) / "bin"
    executable = str(bin_dir / "runcamcasp.py")
    job_tag = "dummy_name"
    prepare_camcasp_checkpoint(job_tag, method, fchk_file.file, driver=[executable],
                               reader=[str(bin_dir / "readfchk.py")], molecule_name=molecule_name, ifexists="delete")
    fchk_file.remove_tmp()
    return executable, job_tag


def exc_partitioning_camcasp(address, camcasp_path, fchk_file_entry, record, worker_id, num_threads=1, max_iter=150, target_dir=None, do_test=False):
    """ """
    tracker=Tracker()
    run_data=None
    try:
        jobname=make_jobname(record['id'], worker_id, job_tag='PART-'+record['method'])
        method=record['method']
        spec=record['Settings']
        assert spec is None, f"You put specifications into your camcasp partitioning for method {method}. Specifications cannot be discerned in this project yet."
        dirname=make_dir(jobname)
        molecule_name='dummy_molecule'
        os.chdir(dirname)

        try:
            loaded_fchk_file=load_fchk_file(address,fchk_file_entry)
            temporary_fchk=temporary_file(loaded_fchk_file)
        except Exception as ex: my_exception(f"Problem while loading fchk_file", ex)
        executable, job_tag = prepare_input(jobname, method, camcasp_path, temporary_fchk, molecule_name=molecule_name)
    except Exception as ex: 
        tracker.add_error(f"Failed in preparing input: {analyse_exception(ex)}")
   
    if tracker.no_error:
        # Run Camcasp
        try:
            #cmd=f"{executable} {job_tag} -d {job_tag} --restart"
            cmd=f"{executable} {job_tag} -d {job_tag} --restart"
            stdout, stderr=run_shell_command(cmd)
        except Exception as ex:
            tracker.add_error(f"Failed running camcasp: {cmd}: {ex}")
    if tracker.no_error:
        try:
            # Output path
            output_path=os.path.join(dirname, job_tag, 'OUT')
            assert os.path.isdir(output_path)
            #
            def get_file(name):
                the_file=os.path.join(output_path, name)
                assert os.path.isfile(the_file), f"Expected solution file does not exist: {the_file}"
                return the_file
        
            from util.util import NAME_BSISA, NAME_LISA , NAME_GDMA , NAME_MBIS 
            
            if method in [NAME_LISA, NAME_BSISA]:
                mom_file=get_file(f"{molecule_name}_ISA-GRID.mom")
                sol_file=get_file(f"{molecule_name}_atoms.ISA")
                sol=molecular_radial_basis(sol_file)
                sol=sol.for_qcAPI()
            elif method in [NAME_GDMA]:
                mom_file=get_file(f"DMA_Z3_L5.mom")
                sol=None
            else: raise Exception(f"Unkown method of tag: {method}")

            mom=multipoles(mom_file).for_qcAPI()

            #mom_file_di=dict(
            #    hostname=os.uname()[1],
            #    path_to_container= os.path.relpath(os.path.dirname(os.path.realpath(mom_file)) , os.environ['HOME'])  ,
            #    path_in_container='.',
            #    file_name=os.path.basename(mom_file),
            #)
            working_directory=os.getcwd()
            files_to_store=[ item for item in glob.glob('*')
                             if not bool(re.search(r'.fchk',item.lower())) and not bool(re.search(r'.mom',item.lower()))
            ]
            mom.update({'id':record['id']})
            if sol is not None:
                sol.update({'id':record['id']})
            run_data=dict(
                files= {MOM_File.__name__:  os.path.realpath(mom_file)},
                sub_entries={
                    Distributed_Multipoles.__name__:mom,
                    ISA_Weights.__name__:  sol,
                },
                run_directory= working_directory,
                to_store=files_to_store,
            )
        except Exception as ex:
            tracker.add_error(f"Failed recovering results: {analyse_exception(ex)}")
    
    if tracker.no_error:
        converged=1
    else:
        converged=0
    # mul_key='multipoles'
    # sol_key='solution'
    # mom_fi_key='mom_file'
    record.update({'status':converged,**tracker.model_dump()})
    run_info={'status':tracker.status, 'status_code':tracker.status_code}
    record.update({"run_data":run_data, 'run_info':run_info})

    return record


if __name__=='__main___':
    raise Exception(f"This script cannot  yet be run as main")