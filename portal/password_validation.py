"""Password rules for passwords chosen in the portal."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext as _


class AlphanumericPasswordValidator:
    """Require letters and numbers only; provisioned temporary passwords remain valid."""

    def validate(self, password, user=None):
        if user is not None and getattr(user, "institution_id", None):
            from .services import provisioned_password_for

            if password == provisioned_password_for(user.institution):
                return
        if not password.isalnum():
            raise ValidationError(
                _("Use letters and numbers only in your password."),
                code="password_not_alphanumeric",
            )

    def get_help_text(self):
        return _("Your password must contain letters and numbers only.")
