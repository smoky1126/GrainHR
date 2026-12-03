"""Monthly attendance check and payroll pipeline."""


def _company_clock():
    """Saved times use the company's clock. A Linux server otherwise runs on UTC."""
    import os
    import time

    if not hasattr(time, "tzset"):
        return
    try:
        from payroll.core.settings import timezone_name

        name = timezone_name()
    except Exception:
        return
    if name and os.environ.get("TZ") != name:
        os.environ["TZ"] = name
        time.tzset()


_company_clock()
