"""
Clear the failed-login counters of one account.

    python manage.py snapadmin_login_unlock alice@example.com
    python manage.py snapadmin_login_unlock alice@example.com --ip 203.0.113.7

Without ``--ip`` only the per-account counter is cleared; the account-and-address
counter cannot be found without the address. See
:func:`snapadmin.limits.login_unlock`. The output never says whether the account
exists, and the audit trail holds a keyed fingerprint instead of the identifier.
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils.crypto import salted_hmac

from snapadmin.limits import _login_account, login_unlock
from snapadmin.models import SnapadminAuditLog


class Command(BaseCommand):
    help = "Clear the failed-login counters of one account."

    def add_arguments(self, parser):
        parser.add_argument("identifier", help="What is typed into the login form.")
        parser.add_argument(
            "--ip",
            default=None,
            help="Also clear the counters of this client address "
            "(account+address and address alone).",
        )

    def handle(self, *args, **options):
        identifier, ip = options["identifier"], options["ip"]
        try:
            login_unlock(identifier, ip=ip)
        except ValueError:
            raise CommandError("--ip is not an IP address.") from None

        fingerprint = salted_hmac(
            "snapadmin.login_unlock", _login_account(identifier), algorithm="sha256"
        ).hexdigest()[:12]
        SnapadminAuditLog.objects.create(
            action=SnapadminAuditLog.Action.UPDATE,
            actor_repr="snapadmin_login_unlock",
            app_label="snapadmin",
            model="login_unlock",
            object_repr=f"Login unlock {fingerprint}",
            changes={"address_counters": {"old": None, "new": ip is not None}},
        )
        self.stdout.write(self.style.SUCCESS("Login counters cleared."))
        if ip is None:
            self.stdout.write("Pass --ip to also clear the counters of a client address.")
