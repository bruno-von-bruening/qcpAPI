#!/usr/bin/env python

import sys, os, importlib, argparse

from qcpAPI.bin.run_server         import main as main_run
from qcpAPI.bin.populate           import main as main_pop
from qcpAPI.bin.spawn_workers      import main as main_spawn
from qcpAPI.bin.client             import main as main_client
from qcpAPI.bin.server_operations  import main as main_operations 
from qcpAPI.bin.probe_server       import main as main_probe_server
from qcpAPI.bin.restart_server     import main as main_restart



class command_options():
    RUN='RUN'
    POPULATE='POPULATE'
    SPAWN_WORKERS='SPAWN_WORKERS'
    CLIENT='CLIENT'
    OPERATIONS='OPERATIONS'
    PROBE_SERVER='PROBE_SERVER'
    RESTART='RESTART'
    __mapper__=dict(
        RUN=[],
        POPULATE=[],
        SPAWN_WORKERS=[],
        CLIENT=[],
        OPERATIONS=[],
        PROBE_SERVER=[],
        RESTART=[],
    )
    @classmethod
    def unique_tag(self,input):
        found=[]
        def trim(z): return z.upper().strip()
        def match(x,y):
            return trim(x)==trim(y)
        for k,v in self.__mapper__.items():
            if any( match(input, x) for x in v+[k]): found+=[k]
        assert len(found)==1
        return found[0]

available_commands=[ command_options.RUN, command_options.POPULATE , command_options.SPAWN_WORKERS,
                    command_options.OPERATIONS, command_options.CLIENT, command_options.PROBE_SERVER,
                    command_options.RESTART,
]

func_mapper=dict(
    RUN           =main_run   ,
    POPULATE      =main_pop   ,
    SPAWN_WORKERS =main_spawn ,
    CLIENT        =main_client,
    OPERATIONS    =main_operations,
    PROBE_SERVER  =main_probe_server,
    RESTART       =main_restart,
)

help_texts={
    command_options.RUN           :"Start the QCP API server",
    command_options.POPULATE      :"Populate the database with tables",
    command_options.SPAWN_WORKERS :"Spawn multiple workers for processing outstanding jobs",
    command_options.CLIENT        :"Run a single worker",
    command_options.OPERATIONS    :"Manage database records",
    command_options.PROBE_SERVER  :"Check the progress of running jobs",
    command_options.RESTART       :"Request a server restart",
}


def usage():
    script_name = os.path.basename(__file__)
    print(f"Usage: {script_name} KEYWORD [args...]")
    print("\nAvailable keywords")
    width = max(len(keyword) for keyword in available_commands)
    for keyword in available_commands:
        print(f"  {keyword:<{width}}  {help_texts[keyword]}")
    print(f"\nRun {script_name} KEYWORD --help for command options.")


def main():
    argv = sys.argv[1:]
    if not argv or argv in (["-h"], ["--help"]):
        usage()
        return

    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("LEAD_KEYWORD", nargs="?", type=str.upper, choices=func_mapper)
    pre_args, remaining = pre_parser.parse_known_args(argv)
    if pre_args.LEAD_KEYWORD is None:
        usage()
        sys.exit(2)

    func_mapper[pre_args.LEAD_KEYWORD](remaining)

    
if __name__=='__main__':
    main()
