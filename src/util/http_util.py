from . import *
import httpx
import requests
from urllib3.exceptions import NewConnectionError


def retry_connect(request, *args, **kwargs):
    """Wait through a short restart only when the request never reached the server."""
    # A read failure could mean that a claim or fill has already committed.
    for delay in (1, 2, 4, 8, 15, None):
        try:
            return request(*args, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, requests.ConnectionError) as error:
            if isinstance(error, requests.ConnectionError) and not isinstance(error, requests.ConnectTimeout):
                cause = error.args[0] if error.args else None
                if not isinstance(getattr(cause, "reason", cause), NewConnectionError):
                    raise
            if delay is None:
                raise
            time.sleep(delay)


@val_call
def check_server_responsiveness(address:str, timemout:float|int=6, negate=False):
    """ If negate I actually expect the command to succeed """
    try:
        if negate:
            response = requests.get(address, timeout=timemout)
        else:
            response = retry_connect(requests.get, address, timeout=timemout)
    except requests.exceptions.Timeout as ex:
        raise ex
    except Exception as ex:
        if not negate:
            raise Exception(f"Could not reach server under address {address}: {ex}")
        return
    
    if response.ok and negate:
        raise Exception(f"Server under address {address} should not be running already!")
    
@val_call
def check_address(address:str, negate=False, 
                  timeout=6, repeats=1, wait=60):
    """ An addresss should have the from http://<hostname>:<port>/ (default port would be 80 but for the moment we will not use that)
    http is implicit and can be defaulted to

    """
    assert ':' in address, f"Expected \':\' character in address since it is required for port"
    if not address.startswith('http://'):
        address=f"http://{address}"


    # Retry only timeouts. Successful uploads need a single availability check.
    for i in range(repeats):
        try:
            check_server_responsiveness(address, timeout, negate=negate)
            return address
        except requests.exceptions.Timeout as exc:
            if i + 1 == repeats:
                raise TimeoutError(f"Server at {address} did not respond after {repeats} repeats "
                                   f"with a timeout of {timeout} seconds") from exc
            time.sleep(wait)
    raise ValueError("repeats must be positive")

pdtc_address=Annotated[ str, BeforeValidator(check_address)]
from functools import partial
pdtc_address_tollerant=Annotated[ str, BeforeValidator( partial(check_address, repeats=10))]
