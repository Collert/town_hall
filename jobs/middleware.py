class AutoCheckoutMiddleware:
    """After midnight, checks out people who forgot to, at their shift's scheduled end,
    checking at most every few minutes as requests come in, so it works without a scheduler
    (jobs/auto_checkout.py). `manage.py auto_check_out` runs it by hand."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from .auto_checkout import run_if_idle
        run_if_idle(request)
        return self.get_response(request)
