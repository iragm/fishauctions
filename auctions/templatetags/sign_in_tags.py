"""The email box in ``account/partials/sign_in_choices.html``, on the sign-in and sign-up pages alike."""

from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def login_code_form(context):
    """An unbound code request form, pre-filled with an address the page already knows."""
    from auctions.login_code import CustomRequestLoginCodeForm

    request = context.get("request")
    email = ""
    form = context.get("form")
    if form is not None and getattr(form, "is_bound", False):
        email = form.data.get("email") or form.data.get("login") or ""
    if request is not None and not email:
        email = request.GET.get("email", "")
    if email and "@" not in email:
        email = ""
    code_form = CustomRequestLoginCodeForm(initial={"email": email})
    # One box under "Sign in or create an account" (sign-in and sign-up alike): the placeholder says
    # what it is for, and aria-label names it for screen readers.
    code_form.fields["email"].label = ""
    code_form.fields["email"].widget.attrs["aria-label"] = "Email"
    return code_form
