"""Recover ORM run-summary fields from a serialized qcp_global_utils report."""


def resource_summary(data):
    # Older worker output may contain only a timing list or phase-level counters.
    if not data or "time_ratios" not in data:
        return {}
    from qcp_global_utils.shell_processes.resource_report import ProcessResourceUsage

    # Recover typed measurements in the units used by the ORM (seconds, percent, GiB).
    usage = ProcessResourceUsage.model_validate(data)
    loads = [(usage.time_ratios.idle, usage.avr_loads.idle),
             (usage.time_ratios.serial, usage.avr_loads.serial),
             (usage.time_ratios.parallel, usage.avr_loads.parallel)]
    return {
        "production_time": usage.real_time,
        "frac_idle": usage.time_ratios.idle,
        "frac_serial": usage.time_ratios.serial,
        "frac_parallel": usage.time_ratios.parallel,
        "load_user_max": usage.max_loads.cpu_user,
        "load_system_max": usage.max_loads.cpu_system,
        "load_total_max": usage.max_loads.cpu_total,
        "load_user_avr": sum(fraction * load.user for fraction, load in loads),
        "load_system_avr": sum(fraction * load.system for fraction, load in loads),
        "load_total_avr": usage.average_cpu_percent,
        "mem_use_max": usage.peak_memory,
        "mem_use_avr": usage.avr_memory,
    }
