from care.emr.api.viewsets.base import emr_exception_handler


class EMRErrorMixin:
    """Render errors in CARE core's ``{"errors": [...]}`` envelope.

    Mix into every plug viewset/APIView so raised exceptions surface with the
    same shape as core. See ``docs/error-response-conventions.md`` in the core
    repo for the contract.
    """

    def get_exception_handler(self):
        return emr_exception_handler
