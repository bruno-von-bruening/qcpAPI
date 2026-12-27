
from . import *
from orm_import.qcAPI_database import RecordStatus
import tqdm
import sys
from http import HTTPStatus

def human_time_duration(seconds:float):
    ''' Convert seconds (duration) to human readable string 
    
    from https://gist.github.com/borgstrom/936ca741e885a1438c374824efb038b3
    '''
    
    if seconds<1.:
        return f'{seconds*1000:.3g} ms'
    if seconds<10.:
        return f'{seconds:.3g} s'
        
    TIME_DURATION_UNITS = (
      ("week","s", 60 * 60 * 24 * 7),
      ("day","s", 60 * 60 * 24),
      ("h","", 60 * 60),
      ("min","", 60),
      ("s","", 1),
    )
    parts = []
    for unit, plur, div in TIME_DURATION_UNITS:
        amount, seconds = divmod(int(seconds), div)
        if amount > 0:
            parts.append(f"{amount} {unit}{plur if amount > 1 else ''}")
    return " ".join(parts)


def progress_counts(body):
    # Keep wire names stable and accept replies from servers without the newer states.
    special = {
        "wait_for_prnt": body.get(RecordStatus.waiting_for_parent.name, 0),
        "fail_prnt": body.get(RecordStatus.failed_parent.name, 0),
        "lost_wkr": body.get(RecordStatus.worker_lost.name, 0),
    }

    # Retries still have work to do. Count them only once in the total.
    failed = body[RecordStatus.failed.name]
    processed = body[RecordStatus.succeeded.name] + failed
    active = body[RecordStatus.pending.name] + body[RecordStatus.running.name]
    total = processed + active + sum(special.values())
    return processed, total, active + special["lost_wkr"], failed, special


def probe_server(address, delay, refresh, property, method):

    request=f"{address}/info/{property}?delay={delay}"
    response = requests.get(request)

    status_code=response.status_code
    if status_code != HTTPStatus.OK:
        detail=response.json()
        if 'detail' in detail:
            detail=detail['detail']
        raise ValueError(f"Error getting initial response for \'{request}\': code={status_code}, details={detail}")

    body = response.json()
    processed, total, pending, failed, special = progress_counts(body)
    if refresh <=0:
        percent = 100 * processed / total if total else 0
        recent_worker = body["recently_active_workers"]
        print(f'[{percent:.2f}%] {processed}/{total} (r,f,w = {pending},{failed},{recent_worker}) '
              + ' '.join(f'{name}={count}' for name, count in special.items()))
        return
    
    try:
        with tqdm.tqdm(total=total, initial=processed, dynamic_ncols=True) as pbar:
            while True:
                response = requests.get(request)

                if response.status_code != HTTPStatus.OK:
                    time.sleep(refresh)
                    continue

                body = response.json()
                current, pbar.total, pending, failed, special = progress_counts(body)
                added = current - processed
                recent_worker = body["recently_active_workers"]
                pbar.set_postfix(
                    {
                        "r,f,w": (pending,failed,recent_worker),
                        **special,
                    }
                )
                if added:
                    pbar.update(added)
                    processed = current
                if pending <= 0:
                    break
                time.sleep(refresh)
    except KeyboardInterrupt:
        pass
