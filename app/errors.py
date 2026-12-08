"""Error types shared by the API process and worker processes."""


class OperationError(ValueError):
    """Raised by an operation when its inputs are invalid (-> error_type 'invalid_input')."""


class ServiceUnavailable(Exception):
    """Raised by an operation when a service it depends on (e.g. a model API) gave no usable answer. Nothing was
    wrong with the request: the task's credits are refunded (-> error_type of the subclass, HTTP 503)."""
    error_type = "service_unavailable"
