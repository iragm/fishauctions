"""The sign-in system's fields: what each box is called and what a browser may fill in or remember.

One rule for every box, so Chrome and Firefox behave the same everywhere:

- **Email boxes** are ``autocomplete="email"`` with ``you@example.com`` as the placeholder: the
  browser offers and remembers addresses when the person has let it.
- **The username-or-email box** beside a password is ``autocomplete="username"``, which is what
  password managers pair with ``current-password``; new passwords are ``new-password``.
- **The emailed code** is ``autocomplete="one-time-code"``: Firefox (since 109) never saves it to form
  history, and phones offer the code from the email. Chrome's handling of the token is not verified.
- **Nothing is said twice.** A label names the box, a placeholder only shows a format, and help text
  is one sentence or nothing. Typed identifiers and codes get no autocapitalize, autocorrect or
  spellcheck, which mangle them on phones.
"""

from allauth.account.forms import (
    AddEmailForm,
    ChangePasswordForm,
    ConfirmLoginCodeForm,
    LoginForm,
    ResetPasswordKeyForm,
    SetPasswordForm,
)

EMAIL_PLACEHOLDER = "you@example.com"
#: Typed exactly: no capital first letter, no "corrections", no red underline.
TYPED_EXACTLY = {"autocapitalize": "none", "autocorrect": "off", "spellcheck": "false"}


def email_box(field, label="Email"):
    field.label = label
    field.help_text = ""
    field.widget.attrs.update({"autocomplete": "email", "placeholder": EMAIL_PLACEHOLDER, **TYPED_EXACTLY})


def password_box(field, label, autocomplete, help_text=None):
    """``help_text=None`` keeps allauth's own (the current password's Forgot link)."""
    field.label = label
    if help_text is not None:
        field.help_text = help_text
    field.widget.attrs.pop("placeholder", None)
    field.widget.attrs["autocomplete"] = autocomplete


class SignInLoginForm(LoginForm):
    """The username-and-password form."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        login = self.fields["login"]
        login.label = "Username or email"
        login.widget.attrs.pop("placeholder", None)
        login.widget.attrs.update({"autocomplete": "username", **TYPED_EXACTLY})
        # The page has its own Forgot password button beside Sign in.
        password_box(self.fields["password"], "Password", "current-password", "")


class SignInConfirmCodeForm(ConfirmLoginCodeForm):
    """The code box: the heading above it already says what to type."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        code = self.fields["code"]
        code.label = ""
        code.widget.attrs.pop("placeholder", None)
        code.widget.attrs.update(
            {
                "autocomplete": "one-time-code",
                "aria-label": "Code",
                "autocapitalize": "characters",
                "autocorrect": "off",
                "spellcheck": "false",
            }
        )


class SignInChangePasswordForm(ChangePasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        password_box(self.fields["oldpassword"], "Current password", "current-password")
        password_box(self.fields["password1"], "New password", "new-password", PASSWORD_HELP)
        password_box(self.fields["password2"], "Confirm new password", "new-password")


class SignInSetPasswordForm(SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        password_box(self.fields["password1"], "New password", "new-password", PASSWORD_HELP)
        password_box(self.fields["password2"], "Confirm new password", "new-password")


class SignInResetPasswordKeyForm(ResetPasswordKeyForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        password_box(self.fields["password1"], "New password", "new-password", PASSWORD_HELP)
        password_box(self.fields["password2"], "Confirm new password", "new-password")


class SignInAddEmailForm(AddEmailForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        email_box(self.fields["email"], "New email")


#: AUTH_PASSWORD_VALIDATORS' four rules as one sentence; the validators still say which one failed.
PASSWORD_HELP = "At least 8 characters, not all numbers, not a common password, and not like your name or email."
