from . import *
from .import_helper import *
from .config import SurfaceOutput


def list_to_string(the_list):
    return json.dumps(the_list)
my_list=Annotated[ List[str], [], PlainSerializer(list_to_string) ]


def process_status(self, code=False):
    if self.no_error and self.no_warning:
        ret=(f"Run finished normally",1)
    elif self.no_error and not self.no_warning:
        ret=(f"Run finished with warning(s)",2)
    elif not self.no_error:
        if self.no_warning:
            ret=(f"Run finished with error(s)",0)
        else:
            ret=(f"Run finished with error(s) and warning(s)",0)
    else:
        raise Exception(f"Forgot case")

    if code:
        return ret[1]
    else:
        return ret[0]

class ClientSettings(myBaseModel):
    """Execution settings shared by every job in a client run."""

    server_address: str
    scratch_dir: pdtc_directory
    config_file: pdtc_file | None = None
    num_threads: int | None = Field(default=None, gt=0)
    memory_GB: float | None = None
    test: bool = False
    output: SurfaceOutput = Field(default_factory=SurfaceOutput)

    @classmethod
    def from_config(cls, config):
        # Pass each job only its execution settings, without the worker registry.
        options = config.client
        return cls(server_address=config.normalized_address, config_file=config.source,
                   scratch_dir=os.path.realpath(options.scratch_dir), num_threads=options.num_threads,
                   memory_GB=options.memory_GB, test=options.test, output=options.output)


@validate_call
def make_jobname(id: int|str, worker_id: str, job_tag: str=None):
    """Generates name of job with provided id, the worker id and an optional prefix tag """
    jobname=f"{id}_wid-{worker_id}"
    if not isinstance(job_tag, type(None)):
        jobname='_'.join([job_tag, jobname])
    return jobname


class Tracker_data(ClientSettings):
    # Each tracker owns the diagnostics and paths for a single job.
    messages    : my_list=[]
    warnings    : my_list=[]
    errors      : my_list=[]
    time_start  : float|None=None
    time_end    : float|None=None

    worker_id: str
    main_record_id: str | int
    job_name: str
    working_dir: str
    archive_exclusions: list[str] = Field(default_factory=list)
    record_type: SQLModelMetaclass
    claimed_producer: tuple[str, str, str] | None = Field(default=None, exclude=True)

    def __init__(self,*args,**kwargs):

        make_auto_jobname=True
        if 'job_name' in kwargs.keys():
            if not kwargs['job_name'] in ['auto',None]:
                make_auto_jobname=False

        if make_auto_jobname:
            kwargs.update({'job_name':'auto'})

        auto_working_dir=True
        if 'working_dir' in kwargs.keys():
            if not kwargs['working_dir'] in ['auto',None]:
                auto_working_dir=False
        if auto_working_dir:
            kwargs['working_dir']='auto'

        super().__init__(*args,**kwargs)
        self.job_name=f"{self.record_type.__name__}_{self.main_record_id}_wid-{self.worker_id}"
        self.working_dir=os.path.join(self.scratch_dir, self.job_name)





class Tracker(Tracker_data):
    def __init__(self, *args, **kwargs):
        time_start=time.time()
        super().__init__(*args, **kwargs, time_start=time_start)
    def model_dump(self,for_database=False,**kwargs):
        if not for_database:
            return super().model_dump(**kwargs)
        else:
            if self.time_end is None:
                self.time_end=time.time()
            kwargs={}
            kwargs.update( (k,getattr(self,k)) for k in ['messages', 'warnings', 'errors'] )
            return dict(
                **kwargs,
                total_time=self.time_end-self.time_start,
                num_threads=self.num_threads,
                memory=self.memory_GB,
            )

    def add_message(self, x):
        self.messages.append(x)
    def add_warning(self, x):
        if x not in self.warnings:
            self.warnings.append(x)
    def add_error(self, x):
        if isinstance(x, list):
            for e in x:
                self.errors.append(str(e))
        else:
            self.errors.append(str(x))
    @property
    def no_error(self):
        return len(self.errors)<1
    @property
    def no_warning(self):
        return len(self.warnings)<1
    @property
    def status(self):
        return process_status(self, code=False)
    @property
    def status_code(self):
        return process_status(self, code=True)
    
    def get_status(self):
        dic=self.model_dump()
        dic.update({'status':self.status, 'status_code':self.status_code})
        return dic
